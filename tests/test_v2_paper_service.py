"""Offline tests for the isolated V2 ``BALANCED_COMPOUNDING`` paper service."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re

import pytest

from interactive_brokers_platform.application.v2_paper_service import (
    V2PaperCyclePlan,
    V2PaperExecutionRunner,
    V2PaperServiceConfig,
    V2QuoteSnapshot,
    build_v2_paper_execution_port,
    build_v2_simplified_target_weights,
    compute_whole_share_deviation_pp,
    evaluate_v2_spread_collar,
    execute_v2_paper_cycle,
    plan_v2_paper_cycle,
    resolve_v2_paper_spec,
    validate_v2_paper_service_config,
)
from interactive_brokers_platform.application.v2_pre_submit_guard import (
    PaperPositionSnapshot,
    V2PreSubmitGuardedExecutionPort,
)
from quant_platform_kit.common.models import ExecutionReport, OrderIntent
from quant_platform_kit.risk import (
    DEFAULT_V2_POLICY_PATH,
    V2PolicySpecError,
    V2SpecNotFrozenError,
    compute_v2_bucket_a_target_weights,
    compute_v2_portfolio_target_weights,
    estimate_ibkr_commission_usd,
    load_v2_policy,
)
from quant_platform_kit.risk.broker_heartbeat import HEARTBEAT_SCHEMA
from quant_platform_kit.risk.capital_scaling import BLOCK_LENGTHS, RiskAction, RiskCurve
from quant_platform_kit.risk.central_halt import build_halt_marker
from quant_platform_kit.risk.execution_cost_drift import (
    ExecutionCostDriftConfig,
    FillCostObservation,
)
from quant_platform_kit.risk.flow_adjusted_hwm import (
    ExternalCashFlow,
    FlowAdjustedHwmState,
)
from quant_platform_kit.risk.twr_capital_ladder import NavCashFlowObservation

NOW = datetime(2026, 12, 8, 15, 0, tzinfo=timezone.utc)
OUTSIDE_SESSION = datetime(2026, 12, 8, 23, 0, tzinfo=timezone.utc)
PAPER_ACCOUNT = "DU0000001"
PAPER_STATE_BUCKET = "gs://example-v2-paper"
PAPER_STATE_PREFIX = PAPER_STATE_BUCKET + "/v2-balanced"
_GS_NEEDLE = "gs:" + "//"
_RAISE = object()


@pytest.fixture(autouse=True)
def _restore_session_guard_datetime(monkeypatch: pytest.MonkeyPatch) -> None:
    from quant_platform_kit.common import session_guarded_execution_port as session_guard

    monkeypatch.setattr(session_guard, "datetime", datetime)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _returns(months: int = 12) -> dict[str, list[float]]:
    return {
        "QQQ": [0.03] * months,
        "SPY": [0.01] * months,
        "XLK": [0.04] * months,
        "IEF": [0.005] * months,
        "GLD": [0.0] * months,
        "SHY": [0.001] * months,
    }


def _spy_closes(last: float = 110.0) -> list[float]:
    return [100.0] * 199 + [last]


def _risk_off_spy_closes() -> list[float]:
    return [100.0] * 200


def _prices() -> dict[str, float]:
    return {
        "QLD": 105.0,
        "QQQ": 520.0,
        "GLD": 245.0,
        "XLK": 235.0,
        "SCHD": 28.0,
        "SHY": 82.0,
        "SPY": 500.0,
        "IEF": 80.0,
    }


def _quotes(**overrides: V2QuoteSnapshot) -> dict[str, V2QuoteSnapshot]:
    quotes = {
        symbol: V2QuoteSnapshot(symbol, price, price * 1.0002)
        for symbol, price in _prices().items()
    }
    quotes.update(overrides)
    return quotes


def _hwm(
    equity_usd: float = 50_000.0,
    *,
    twr_index: float = 1.0,
    twr_peak_index: float = 1.0,
) -> FlowAdjustedHwmState:
    return FlowAdjustedHwmState(
        equity_usd=equity_usd,
        governed_hwm_usd=max(float(equity_usd), 50_000.0),
        twr_index=twr_index,
        twr_peak_index=twr_peak_index,
        bankroll_twr_index=twr_index,
        bankroll_twr_peak_index=twr_peak_index,
    )


def _config(**overrides: object) -> V2PaperServiceConfig:
    base: dict[str, object] = {
        "service_name": "ibkr-v2-paper-balanced",
        "account_id": PAPER_ACCOUNT,
        "frozen_paper_nav_usd": 50_000.0,
        "dry_run_only": True,
    }
    base.update(overrides)
    return V2PaperServiceConfig(**base)  # type: ignore[arg-type]


def _active_config(**overrides: object) -> V2PaperServiceConfig:
    base: dict[str, object] = {
        "dry_run_only": False,
        "paper_enabled": True,
    }
    base.update(overrides)
    return _config(**base)


def _frozen_spec_payload() -> dict[str, object]:
    payload = json.loads(Path(DEFAULT_V2_POLICY_PATH).read_text(encoding="utf-8"))
    payload["status"] = "frozen"
    return payload


@pytest.fixture
def frozen_spec_path(tmp_path: Path) -> Path:
    path = tmp_path / "v2-policy-frozen.json"
    path.write_text(json.dumps(_frozen_spec_payload(), indent=2), encoding="utf-8")
    return path


@pytest.fixture
def frozen_spec(frozen_spec_path: Path):
    return load_v2_policy(frozen_spec_path)


@pytest.fixture
def draft_spec_path(tmp_path: Path) -> Path:
    payload = json.loads(Path(DEFAULT_V2_POLICY_PATH).read_text(encoding="utf-8"))
    path = tmp_path / "v2-policy-draft.json"
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


@pytest.fixture
def retired_spec_path(tmp_path: Path) -> Path:
    payload = _frozen_spec_payload()
    payload["status"] = "retired"
    path = tmp_path / "v2-policy-retired.json"
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


@pytest.fixture
def mean_spec_path(tmp_path: Path) -> Path:
    payload = _frozen_spec_payload()
    payload["capital_scaling"]["smoothing_mode"] = "mean_63_sessions"  # type: ignore[index]
    path = tmp_path / "v2-policy-mean.json"
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _plan(frozen_spec_path: Path, **overrides: object) -> V2PaperCyclePlan:
    params: dict[str, object] = {
        "config": _config(),
        "prior_hwm_state": _hwm(),
        "prior_scaling_state": None,
        "prior_net_deposits_usd": 50_000.0,
        "ending_equity_usd": 50_000.0,
        "settled_cash_usd": 50_000.0,
        "monthly_total_returns": _returns(),
        "spy_daily_closes": _spy_closes(),
        "prior_regime_risk_on": True,
        "prices_usd": _prices(),
        "current_shares": {},
        "quotes": _quotes(),
        "spec_path": frozen_spec_path,
    }
    params.update(overrides)
    return plan_v2_paper_cycle(**params)  # type: ignore[arg-type]


def _clear_marker(now: datetime = NOW) -> dict[str, object]:
    return build_halt_marker(
        halted=False,
        reason="CLEAR",
        updated_at=now - timedelta(minutes=1),
    )


def _observation(
    source: str,
    *,
    now: datetime = NOW,
    status: str = "ok",
    latency_ms: float = 10.0,
) -> dict[str, object]:
    return {
        "schema": HEARTBEAT_SCHEMA,
        "source": source,
        "status": status,
        "observed_at": _iso(now - timedelta(seconds=10)),
        "latency_ms": latency_ms,
    }


def _healthy_observations(now: datetime = NOW) -> list[dict[str, object]]:
    return [
        _observation(source, now=now)
        for source in ("ibkr_gateway", "market_data", "vps_probe")
    ]


def _loader(value: object):
    def load() -> object:
        if value is _RAISE:
            raise RuntimeError("loader failed")
        return value

    return load


class _Clock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment


class _Delegate:
    def __init__(self) -> None:
        self.submitted: list[OrderIntent] = []

    def submit_order(self, order: OrderIntent) -> ExecutionReport:
        self.submitted.append(order)
        return ExecutionReport(
            symbol=order.symbol,
            side=order.side,
            quantity=order.quantity,
            status="submitted",
            broker_order_id=f"ord-{len(self.submitted)}",
        )


class _RejectFirstDelegate(_Delegate):
    def submit_order(self, order: OrderIntent) -> ExecutionReport:
        report = super().submit_order(order)
        if len(self.submitted) == 1:
            return ExecutionReport(
                symbol=order.symbol,
                side=order.side,
                quantity=order.quantity,
                status="rejected",
                broker_order_id=None,
            )
        return report


def _execute(
    frozen_spec_path: Path,
    *,
    config: V2PaperServiceConfig | None = None,
    delegate: _Delegate | None = None,
    current_shares: dict[str, int] | None = None,
    now: datetime = NOW,
    marker: object = _RAISE,
    observations: object = _RAISE,
    paper_positions: object = _RAISE,
    **overrides: object,
):
    actual_delegate = delegate if delegate is not None else _Delegate()
    positions_loader = None
    if paper_positions is _RAISE:
        positions_loader = _loader(
            PaperPositionSnapshot(
                observed_at=now,
                positions={"QLD": 100.0},
            )
        )
    elif paper_positions is not None:
        positions_loader = _loader(paper_positions)
    params: dict[str, object] = {
        "config": config if config is not None else _active_config(),
        "prior_hwm_state": _hwm(),
        "prior_scaling_state": None,
        "prior_net_deposits_usd": 50_000.0,
        "ending_equity_usd": 50_000.0,
        "settled_cash_usd": 50_000.0,
        "monthly_total_returns": _returns(),
        "spy_daily_closes": _spy_closes(),
        "prior_regime_risk_on": True,
        "prices_usd": _prices(),
        "current_shares": current_shares if current_shares is not None else {},
        "quotes": _quotes(),
        "spec_path": frozen_spec_path,
        "delegate": actual_delegate,
        "load_halt_marker": _loader(_clear_marker(now) if marker is _RAISE else marker),
        "load_heartbeat_observations": _loader(
            _healthy_observations(now) if observations is _RAISE else observations
        ),
        "load_paper_positions": positions_loader,
        "now": _Clock(now),
    }
    params.update(overrides)
    result = execute_v2_paper_cycle(**params)  # type: ignore[arg-type]
    return result, actual_delegate


def _persistent_guard(
    frozen_spec_path: Path,
    delegate: _Delegate,
    *,
    snapshot: PaperPositionSnapshot,
    decision: object,
    config: V2PaperServiceConfig | None = None,
):
    return build_v2_paper_execution_port(
        delegate,
        config=config if config is not None else _active_config(),
        spec_path=frozen_spec_path,
        load_halt_marker=_loader(_clear_marker()),
        load_heartbeat_observations=_loader(_healthy_observations()),
        load_capital_scaling_decision=_loader(decision),
        load_paper_positions=_loader(snapshot),
        now=_Clock(NOW),
    )


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_valid_config_and_default_posture() -> None:
    config = _config()
    assert validate_v2_paper_service_config(config) == ()
    assert config.execution_mode == "paper"
    assert config.risk_tier == "BALANCED_COMPOUNDING"
    assert config.commission_schedule == "PRO_TIERED"
    assert config.whole_share_only is True
    assert config.max_half_spread_bps == pytest.approx(25.0)
    assert config.dry_run_only is True
    assert config.paper_enabled is False
    assert config.allow_draft_spec_for_dry_run is False
    assert config.live_enabled is False
    assert config.pilot_live_enabled is False
    assert config.kelly_enabled is False
    assert config.stop_loss_return_enabled is False
    assert config.external_reserve_h_usd == 0.0
    assert config.margin_enabled is False
    assert config.options_enabled is False
    assert config.futures_enabled is False
    assert config.state_prefix is None


@pytest.mark.parametrize(
    ("changes", "expected_code"),
    [
        ({"execution_mode": "live"}, "EXECUTION_MODE_MUST_BE_PAPER"),
        ({"service_name": "ibkr-v2-balanced"}, "PAPER_SERVICE_NAME_MUST_CONTAIN_PAPER"),
        ({"service_name": "ibkr-v2-paper-live"}, "PAPER_SERVICE_NAME_MUST_NOT_CONTAIN_LIVE"),
        ({"service_name": "ibkr-tqqq-paper"}, "LEGACY_LIVE_PROFILE_FORBIDDEN"),
        ({"service_name": "ibkr-TQQQ-paper"}, "LEGACY_LIVE_PROFILE_FORBIDDEN"),
        ({"service_name": "ibkr-soxl-soxx-paper"}, "LEGACY_LIVE_PROFILE_FORBIDDEN"),
        ({"service_name": "ibkr-global-etf-rotation-paper"}, "LEGACY_LIVE_PROFILE_FORBIDDEN"),
        ({"service_name": "ibkr-russell-top50-paper"}, "LEGACY_LIVE_PROFILE_FORBIDDEN"),
        ({"account_id": "U1234567"}, "PAPER_ACCOUNT_MUST_BE_DU_SIMULATED"),
        ({"frozen_paper_nav_usd": 0.0}, "INVALID_FROZEN_PAPER_NAV_USD"),
        ({"frozen_paper_nav_usd": -1.0}, "INVALID_FROZEN_PAPER_NAV_USD"),
        ({"frozen_paper_nav_usd": True}, "INVALID_FROZEN_PAPER_NAV_USD"),
        ({"frozen_paper_nav_usd": math.inf}, "INVALID_FROZEN_PAPER_NAV_USD"),
        ({"risk_tier": "GROWTH_COMPOUNDING"}, "RISK_TIER_MUST_BE_BALANCED_COMPOUNDING"),
        ({"commission_schedule": "PRO_FIXED"}, "UNSUPPORTED_COMMISSION_SCHEDULE"),
        ({"whole_share_only": False}, "WHOLE_SHARE_API_REQUIRED"),
        ({"max_half_spread_bps": 0.0}, "INVALID_MAX_HALF_SPREAD_BPS"),
        ({"max_half_spread_bps": True}, "INVALID_MAX_HALF_SPREAD_BPS"),
        ({"live_enabled": True}, "LIVE_MUST_REMAIN_OFF"),
        ({"pilot_live_enabled": True}, "PILOT_LIVE_MUST_REMAIN_OFF"),
        ({"kelly_enabled": True}, "KELLY_MUST_REMAIN_OFF"),
        ({"stop_loss_return_enabled": True}, "STOP_LOSS_RETURN_MUST_REMAIN_OFF"),
        ({"external_reserve_h_usd": 1.0}, "EXTERNAL_RESERVE_H_MUST_BE_ZERO"),
        ({"external_reserve_h_usd": True}, "EXTERNAL_RESERVE_H_MUST_BE_ZERO"),
        ({"margin_enabled": True}, "MARGIN_MUST_BE_DISABLED"),
        ({"options_enabled": True}, "OPTIONS_MUST_BE_DISABLED"),
        ({"futures_enabled": True}, "FUTURES_MUST_BE_DISABLED"),
        (
            {"paper_enabled": True, "dry_run_only": True},
            "PAPER_ENABLED_REQUIRES_DRY_RUN_FALSE",
        ),
        (
            {"allow_draft_spec_for_dry_run": True, "dry_run_only": False},
            "DRAFT_SPEC_ONLY_ALLOWED_IN_DRY_RUN",
        ),
        (
            {
                "allow_draft_spec_for_dry_run": True,
                "dry_run_only": False,
                "paper_enabled": True,
            },
            "DRAFT_SPEC_ONLY_ALLOWED_IN_DRY_RUN",
        ),
    ],
)
def test_config_rejects_unsafe_values(
    changes: dict[str, object],
    expected_code: str,
) -> None:
    config = replace(_config(), **changes)
    assert expected_code in validate_v2_paper_service_config(config)


@pytest.mark.parametrize(
    "state_prefix",
    [
        PAPER_STATE_BUCKET,
        PAPER_STATE_BUCKET + "/v2-balanced?query=1",
        PAPER_STATE_BUCKET + "/v2-balanced#fragment",
        " " + PAPER_STATE_PREFIX,
        PAPER_STATE_PREFIX + "\n",
        "https://example-v2-paper/v2-balanced",
    ],
)
def test_config_rejects_invalid_state_prefix(state_prefix: str) -> None:
    config = replace(_config(), state_prefix=state_prefix)
    assert "INVALID_STATE_PREFIX_URI" in validate_v2_paper_service_config(config)


def test_config_accepts_valid_state_prefix() -> None:
    config = replace(_config(), state_prefix=PAPER_STATE_PREFIX)
    assert validate_v2_paper_service_config(config) == ()


def test_to_pre_submit_guard_config_normalizes_and_freezes_switches() -> None:
    config = _active_config()
    guard = config.to_pre_submit_guard_config(
        defensive_symbols=frozenset({"shy"})
    )
    assert guard.mode == "paper"
    assert guard.service_name == config.service_name
    assert guard.account_id == config.account_id
    assert guard.live_enabled is False
    assert guard.paper_enabled is True
    assert guard.pilot_live_enabled is False
    assert guard.kelly_enabled is False
    assert guard.stop_loss_return_enabled is False
    assert guard.external_reserve_h_usd == 0.0
    assert guard.defensive_symbols == frozenset({"SHY"})

    dry_run_guard = _config().to_pre_submit_guard_config()
    assert dry_run_guard.paper_enabled is False
    assert dry_run_guard.defensive_symbols == frozenset({"SHY"})


def test_to_pre_submit_guard_config_raises_for_invalid_config() -> None:
    with pytest.raises(ValueError):
        _config(live_enabled=True).to_pre_submit_guard_config()


def test_config_tuning_fields_match_guard_rules() -> None:
    bad_sources = replace(_config(), required_heartbeat_sources=())
    assert "INVALID_REQUIRED_HEARTBEAT_SOURCES" in validate_v2_paper_service_config(bad_sources)
    bad_halt = replace(_config(), halt_max_age=timedelta(0))
    assert "INVALID_HALT_MAX_AGE" in validate_v2_paper_service_config(bad_halt)
    bad_positions = replace(_config(), paper_positions_max_age=timedelta(0))
    assert "INVALID_PAPER_POSITIONS_MAX_AGE" in validate_v2_paper_service_config(bad_positions)


# ---------------------------------------------------------------------------
# V7 spread collar
# ---------------------------------------------------------------------------


def test_spread_collar_passes_with_valid_quotes() -> None:
    tripped, reasons, half_spreads = evaluate_v2_spread_collar(
        _quotes(),
        required_symbols=["QLD", "SHY"],
    )
    assert tripped is False
    assert reasons == ()
    assert set(half_spreads) == {"QLD", "SHY"}


@pytest.mark.parametrize(
    ("quotes", "reason"),
    [
        (None, "MISSING_V7_QUOTES"),
        ({"QLD": V2QuoteSnapshot("QQQ", 100.0, 101.0)}, "MISSING_QUOTE_QLD"),
        ({"QLD": V2QuoteSnapshot("QLD", 0.0, 101.0)}, "INVALID_QUOTE_QLD"),
        ({"QLD": V2QuoteSnapshot("QLD", 101.0, 100.0)}, "CROSSED_QUOTE_QLD"),
        ({"QLD": V2QuoteSnapshot("QLD", 100.0, 101.0)}, "V7_ABNORMAL_SPREAD_QLD"),
    ],
)
def test_spread_collar_trips_fail_closed(
    quotes: object,
    reason: str,
) -> None:
    tripped, reasons, _ = evaluate_v2_spread_collar(
        quotes,  # type: ignore[arg-type]
        required_symbols=["QLD"],
        max_half_spread_bps=25.0,
    )
    assert tripped is True
    assert reason in reasons


@pytest.mark.parametrize(
    "required_symbols",
    [
        "QLD",
        b"QLD",
        {"QLD": 1},
        [],
        [""],
        ["   "],
        [None],
    ],
)
def test_spread_collar_rejects_invalid_required_symbols(
    required_symbols: object,
) -> None:
    tripped, reasons, _ = evaluate_v2_spread_collar(
        {},
        required_symbols=required_symbols,  # type: ignore[arg-type]
    )
    assert tripped is True
    assert reasons == ("INVALID_REQUIRED_SYMBOLS",)


def test_spread_collar_deduplicates_normalized_symbols() -> None:
    tripped, reasons, half_spreads = evaluate_v2_spread_collar(
        _quotes(),
        required_symbols=["QLD", "qld", "QLD"],
    )
    assert tripped is False
    assert reasons == ()
    assert set(half_spreads) == {"QLD"}


def test_spread_collar_rejects_invalid_threshold_and_mapping() -> None:
    tripped, reasons, _ = evaluate_v2_spread_collar(
        _quotes(),
        required_symbols=["QLD"],
        max_half_spread_bps=0.0,
    )
    assert tripped is True
    assert "INVALID_V7_SPREAD_COLLAR_BPS" in reasons

    tripped, reasons, _ = evaluate_v2_spread_collar(
        [],  # type: ignore[arg-type]
        required_symbols=["QLD"],
    )
    assert tripped is True
    assert "INVALID_V7_QUOTES_MAPPING" in reasons


# ---------------------------------------------------------------------------
# V2-S0 spec freeze gate
# ---------------------------------------------------------------------------


def test_packaged_draft_spec_requires_explicit_dry_run_opt_in() -> None:
    with pytest.raises(V2SpecNotFrozenError):
        resolve_v2_paper_spec()
    draft = resolve_v2_paper_spec(allow_draft=True)
    assert draft.status == "draft_pending_owner_freeze"


def test_frozen_spec_passes_require_frozen(frozen_spec_path: Path) -> None:
    spec = resolve_v2_paper_spec(spec_path=frozen_spec_path)
    assert spec.status == "frozen"
    spec.require_frozen()


def test_retired_spec_is_rejected_even_for_draft_dry_run(
    retired_spec_path: Path,
) -> None:
    with pytest.raises(V2SpecNotFrozenError):
        resolve_v2_paper_spec(spec_path=retired_spec_path, allow_draft=True)


def test_resolve_rejects_non_spec_and_incomplete_spec(
    frozen_spec_path: Path,
) -> None:
    with pytest.raises(V2PolicySpecError):
        resolve_v2_paper_spec(object(), allow_draft=True)  # type: ignore[arg-type]

    spec = load_v2_policy(frozen_spec_path)
    stripped = replace(
        spec,
        spec={
            key: value
            for key, value in spec.spec.items()
            if key != "whole_share_representability"
        },
    )
    with pytest.raises(V2PolicySpecError):
        resolve_v2_paper_spec(stripped)


def test_plan_allows_packaged_draft_only_in_explicit_dry_run(
    frozen_spec_path: Path,
) -> None:
    draft_config = _config(allow_draft_spec_for_dry_run=True)
    plan = _plan(
        frozen_spec_path,
        config=draft_config,
        spec_path=None,
    )
    assert plan.ok is True
    assert plan.spec_status == "draft_pending_owner_freeze"
    assert plan.spec_frozen is False
    assert plan.dry_run_with_draft_spec is True
    assert plan.order_intents

    blocked = _plan(
        frozen_spec_path,
        config=_config(allow_draft_spec_for_dry_run=False),
        spec_path=None,
    )
    assert blocked.ok is False
    assert "V2_SPEC_NOT_FROZEN" in blocked.fail_closed_reasons
    assert blocked.order_intents == ()


def test_active_plan_and_execution_port_reject_draft_spec(
    draft_spec_path: Path,
) -> None:
    plan = _plan(
        draft_spec_path,
        config=_active_config(),
        spec_path=draft_spec_path,
    )
    assert plan.ok is False
    assert "V2_SPEC_NOT_FROZEN" in plan.fail_closed_reasons

    with pytest.raises(V2SpecNotFrozenError):
        build_v2_paper_execution_port(
            _Delegate(),
            config=_active_config(),
            spec_path=draft_spec_path,
            load_halt_marker=_loader(_clear_marker()),
            load_heartbeat_observations=_loader(_healthy_observations()),
            load_capital_scaling_decision=_loader(None),
            now=_Clock(NOW),
        )


def test_dry_run_execution_port_accepts_draft_with_opt_in(
    draft_spec_path: Path,
) -> None:
    port = build_v2_paper_execution_port(
        _Delegate(),
        config=_config(allow_draft_spec_for_dry_run=True),
        spec_path=draft_spec_path,
        load_halt_marker=_loader(_clear_marker()),
        load_heartbeat_observations=_loader(_healthy_observations()),
        load_capital_scaling_decision=_loader(None),
        now=_Clock(NOW),
    )
    assert port is not None


# ---------------------------------------------------------------------------
# Whole-share representability and fallback
# ---------------------------------------------------------------------------


def test_whole_share_deviation_matches_documented_formula() -> None:
    prices = {"QLD": 105.0, "SCHD": 28.0, "SHY": 82.0}
    weights = {"QLD": 0.455, "SCHD": 0.195, "SHY": 0.35}
    shares = {symbol: int((1500.0 * weight) // prices[symbol]) for symbol, weight in weights.items()}
    invested = sum(shares[symbol] * prices[symbol] for symbol in weights)
    idle = max(0.0, 1500.0 - invested) / 1500.0
    expected = (
        sum(
            abs((shares[symbol] * prices[symbol]) / 1500.0 - weight)
            for symbol, weight in weights.items()
        )
        + idle
    ) * 100.0
    assert compute_whole_share_deviation_pp(1500.0, weights, prices) == pytest.approx(
        expected
    )


def test_whole_share_deviation_uses_decimal_floor() -> None:
    # 100.0 * 0.29 is 28.999999999999996 in binary float, which floors to zero
    # shares at a $29 price; Decimal keeps the exact 29 and buys one share.
    assert compute_whole_share_deviation_pp(
        100.0, {"X": 0.29}, {"X": 29.0}
    ) == pytest.approx(71.0)


@pytest.mark.parametrize(
    ("equity", "weights", "prices"),
    [
        (0.0, {"X": 1.0}, {"X": 1.0}),
        (100.0, {}, {"X": 1.0}),
        (100.0, {"X": 1.0}, {}),
        (100.0, {"X": -0.1}, {"X": 1.0}),
    ],
)
def test_whole_share_deviation_rejects_invalid_inputs(
    equity: float,
    weights: dict[str, float],
    prices: dict[str, float],
) -> None:
    with pytest.raises(ValueError):
        compute_whole_share_deviation_pp(equity, weights, prices)


def test_simplified_target_weights_merge_cash_proxy(frozen_spec) -> None:
    risk_on = build_v2_simplified_target_weights(
        spec=frozen_spec,
        regime_risk_on=True,
        lambda_eff=0.65,
    )
    assert risk_on == pytest.approx(
        {"QLD": 0.455, "SCHD": 0.195, "SHY": 0.35}
    )

    risk_off = build_v2_simplified_target_weights(
        spec=frozen_spec,
        regime_risk_on=False,
        lambda_eff=0.65,
    )
    assert risk_off == pytest.approx({"SCHD": 0.195, "SHY": 0.805})

    assert build_v2_simplified_target_weights(
        spec=frozen_spec,
        regime_risk_on=True,
        lambda_eff=0.0,
    ) == pytest.approx({"SHY": 1.0})


def test_simplified_target_weights_reject_invalid_lambda(frozen_spec) -> None:
    with pytest.raises(ValueError):
        build_v2_simplified_target_weights(
            spec=frozen_spec,
            regime_risk_on=True,
            lambda_eff=1.5,
        )


@pytest.mark.parametrize("equity", [1500.0, 3500.0])
def test_small_account_switches_to_simplified_fallback(
    frozen_spec_path: Path,
    equity: float,
) -> None:
    plan = _plan(
        frozen_spec_path,
        config=_config(frozen_paper_nav_usd=equity),
        prior_net_deposits_usd=equity,
        ending_equity_usd=equity,
        settled_cash_usd=equity,
        prior_hwm_state=_hwm(equity),
    )
    assert plan.ok is True
    assert plan.used_simplified_fallback is True
    assert plan.effective_deviation_pp < plan.full_deviation_pp
    assert plan.full_deviation_pp > 10.0
    assert plan.effective_target_weights == pytest.approx(
        {"QLD": 0.455, "SCHD": 0.195, "SHY": 0.35}
    )
    assert "WHOLE_SHARE_SIMPLIFIED_FALLBACK_ACTIVE" in plan.notices


def test_simplified_fallback_failure_preserves_full_reason_code(
    frozen_spec_path: Path,
    frozen_spec,
) -> None:
    payload = dict(frozen_spec.spec)
    representability = dict(payload["whole_share_representability"])
    representability.pop("simplified_fallback")
    payload["whole_share_representability"] = representability
    mutated = replace(frozen_spec, spec=payload)
    params: dict[str, object] = {
        "config": _config(frozen_paper_nav_usd=1500.0),
        "prior_net_deposits_usd": 1500.0,
        "ending_equity_usd": 1500.0,
        "settled_cash_usd": 1500.0,
        "prior_hwm_state": _hwm(1500.0),
        "spec": mutated,
        "spec_path": None,
    }

    plan = _plan(frozen_spec_path, **params)
    assert plan.fail_closed_reasons == ("WHOLE_SHARE_SIMPLIFIED_FALLBACK_FAILED",)
    assert plan.order_intents == ()

    with_reports = _plan(
        frozen_spec_path,
        **params,
        nav_observations=(NavCashFlowObservation(date(2026, 12, 8), 0.0),),
    )
    assert with_reports.fail_closed_reasons[0] == "WHOLE_SHARE_SIMPLIFIED_FALLBACK_FAILED"
    assert "INVALID_TWR_LADDER_INPUT" in with_reports.fail_closed_reasons


def test_large_account_keeps_full_v2_target(frozen_spec_path: Path) -> None:
    plan = _plan(frozen_spec_path)
    assert plan.ok is True
    assert plan.used_simplified_fallback is False
    assert plan.effective_target_weights == pytest.approx(plan.full_target_weights)
    assert plan.full_deviation_pp <= 10.0
    assert "WHOLE_SHARE_SIMPLIFIED_FALLBACK_ACTIVE" not in plan.notices


def test_risk_off_small_account_uses_cash_proxy_in_fallback(
    frozen_spec_path: Path,
) -> None:
    plan = _plan(
        frozen_spec_path,
        config=_config(frozen_paper_nav_usd=1500.0),
        prior_net_deposits_usd=1500.0,
        ending_equity_usd=1500.0,
        settled_cash_usd=1500.0,
        prior_hwm_state=_hwm(1500.0),
        prior_regime_risk_on=False,
        spy_daily_closes=_risk_off_spy_closes(),
    )
    assert plan.used_simplified_fallback is True
    assert plan.effective_target_weights == pytest.approx(
        {"SCHD": 0.195, "SHY": 0.805}
    )


def test_limit_order_intents_use_bid_for_sells_and_ask_for_buys(
    frozen_spec_path: Path,
) -> None:
    quotes = _quotes()
    plan = _plan(
        frozen_spec_path,
        order_type="limit",
        current_shares={"QLD": 100},
        quotes=quotes,
    )
    assert plan.ok is True
    sell = next(intent for intent in plan.order_intents if intent.side == "sell")
    buy = next(intent for intent in plan.order_intents if intent.side == "buy")
    assert sell.limit_price == pytest.approx(quotes[sell.symbol].bid_usd)
    assert buy.limit_price == pytest.approx(quotes[buy.symbol].ask_usd)
    sides = [intent.side for intent in plan.order_intents]
    assert sides == sorted(sides, key=lambda side: 0 if side == "sell" else 1)


# ---------------------------------------------------------------------------
# V2 signal, OD-12 scaling, and action table
# ---------------------------------------------------------------------------


def test_balanced_nav_below_reference_uses_lambda_065_and_bucket_b(
    frozen_spec_path: Path,
    frozen_spec,
) -> None:
    plan = _plan(
        frozen_spec_path,
        config=_config(frozen_paper_nav_usd=15_000.0),
        prior_net_deposits_usd=15_000.0,
        ending_equity_usd=15_000.0,
        settled_cash_usd=15_000.0,
        prior_hwm_state=_hwm(15_000.0),
    )
    assert plan.ok is True
    assert plan.lambda_eff == pytest.approx(0.65)
    assert plan.scaling_decision is not None
    assert plan.scaling_decision.dd_eff_current == pytest.approx(0.30)
    bucket_a = compute_v2_bucket_a_target_weights(
        monthly_total_returns=_returns(),
        spy_daily_closes=_spy_closes(),
        prior_regime_risk_on=True,
        policy=frozen_spec.policy,
    )
    portfolio = compute_v2_portfolio_target_weights(
        bucket_a=bucket_a,
        bucket_b_symbol=frozen_spec.bucket_b_symbol,
        bucket_b_weight=frozen_spec.bucket_b_weight,
    )
    expected = {
        symbol: 0.65 * weight
        for symbol, weight in portfolio.target_weights.items()
    }
    expected["SHY"] = expected.get("SHY", 0.0) + 0.35
    assert plan.full_target_weights == pytest.approx(expected)
    assert plan.full_target_weights["SCHD"] == pytest.approx(0.195)


def test_balanced_nav_above_reference_reduces_lambda(
    frozen_spec_path: Path,
) -> None:
    plan = _plan(
        frozen_spec_path,
        config=_config(frozen_paper_nav_usd=200_000.0),
        prior_net_deposits_usd=200_000.0,
        ending_equity_usd=200_000.0,
        settled_cash_usd=200_000.0,
        prior_hwm_state=_hwm(200_000.0),
    )
    assert plan.ok is True
    assert plan.scaling_decision is not None
    assert plan.scaling_decision.dd_eff_current < 0.30
    assert plan.lambda_eff is not None
    assert plan.lambda_eff < 0.65


def test_net_deposits_isolation_ignores_market_moves(
    frozen_spec_path: Path,
) -> None:
    gain = _plan(
        frozen_spec_path,
        config=_config(frozen_paper_nav_usd=15_000.0),
        prior_net_deposits_usd=15_000.0,
        ending_equity_usd=20_000.0,
    )
    loss = _plan(
        frozen_spec_path,
        config=_config(frozen_paper_nav_usd=15_000.0),
        prior_net_deposits_usd=15_000.0,
        ending_equity_usd=12_000.0,
        prior_hwm_state=_hwm(20_000.0, twr_index=1.0, twr_peak_index=1.0),
    )
    assert gain.nav_s == pytest.approx(15_000.0)
    assert loss.nav_s == pytest.approx(15_000.0)
    assert gain.ending_equity_usd == pytest.approx(20_000.0)
    assert loss.ending_equity_usd == pytest.approx(12_000.0)
    assert gain.hwm_update is not None and loss.hwm_update is not None
    assert gain.hwm_update.next_state.twr_index != pytest.approx(1.0)
    assert loss.hwm_update.next_state.twr_index != pytest.approx(1.0)


def test_mean_63_sessions_nav_mode(
    mean_spec_path: Path,
) -> None:
    ledger = [15_000.0] * 62 + [21_000.0]
    plan = _plan(
        mean_spec_path,
        config=_config(frozen_paper_nav_usd=15_000.0),
        prior_net_deposits_usd=15_000.0,
        ending_equity_usd=21_000.0,
        session_ledger_navs=ledger,
    )
    assert plan.ok is True
    assert plan.nav_s == pytest.approx(sum(ledger) / 63.0)

    missing = _plan(
        mean_spec_path,
        config=_config(frozen_paper_nav_usd=15_000.0),
        prior_net_deposits_usd=15_000.0,
        ending_equity_usd=21_000.0,
        session_ledger_navs=None,
    )
    assert missing.ok is False
    assert "MISSING_SESSION_LEDGER_NAVS" in missing.fail_closed_reasons


def test_rebalance_false_is_daily_risk_check_only(
    frozen_spec_path: Path,
) -> None:
    first = _plan(frozen_spec_path)
    assert first.scaling_decision is not None
    assert first.hwm_update is not None
    daily = _plan(
        frozen_spec_path,
        prior_hwm_state=first.hwm_update.next_state,
        prior_scaling_state=first.scaling_decision.state,
        ending_equity_usd=49_000.0,
        rebalance=False,
    )
    assert daily.ok is True
    assert daily.rebalance is False
    assert daily.order_intents == ()
    assert daily.proposals == {}
    assert daily.decision_card_amounts["nav_x_dd_eff_current"] == pytest.approx(
        49_000.0 * daily.scaling_decision.dd_eff_current
    )
    assert daily.decision_card_amounts["nav_x_dd_act"] == pytest.approx(
        49_000.0 * daily.scaling_decision.state.dd_act
    )


def test_rebalance_false_no_new_risk_pauses_promotion_and_notifies(
    frozen_spec_path: Path,
) -> None:
    first = _plan(
        frozen_spec_path,
        ending_equity_usd=35_000.0,
        settled_cash_usd=35_000.0,
        current_shares={"QLD": 200},
    )
    assert first.scaling_decision is not None
    assert first.hwm_update is not None
    daily = _plan(
        frozen_spec_path,
        prior_hwm_state=first.hwm_update.next_state,
        prior_scaling_state=first.scaling_decision.state,
        ending_equity_usd=34_000.0,
        settled_cash_usd=34_000.0,
        current_shares={"QLD": 200},
        rebalance=False,
    )
    assert daily.scaling_decision is not None
    assert daily.scaling_decision.action is RiskAction.NO_NEW_RISK
    assert daily.lambda_eff is None
    assert "OD12_NO_NEW_RISK_NO_AUTO_LIQUIDATE" in daily.notices
    assert daily.promotion_paused is True
    assert daily.order_intents == ()


def test_rebalance_false_no_new_risk_notifies_before_signal_failure(
    frozen_spec_path: Path,
) -> None:
    first = _plan(frozen_spec_path)
    assert first.scaling_decision is not None
    assert first.hwm_update is not None
    daily = _plan(
        frozen_spec_path,
        prior_hwm_state=first.hwm_update.next_state,
        prior_scaling_state=first.scaling_decision.state,
        ending_equity_usd=34_000.0,
        settled_cash_usd=34_000.0,
        current_shares={"QLD": 200},
        monthly_total_returns={},
        rebalance=False,
    )
    assert daily.scaling_decision is not None
    assert daily.scaling_decision.action is RiskAction.NO_NEW_RISK
    assert daily.promotion_paused is True
    assert "OD12_NO_NEW_RISK_NO_AUTO_LIQUIDATE" in daily.notices
    assert "OD12_PAUSE_NEW_MONEY_RISK_BUYS_PAUSED" not in daily.notices


def test_first_session_must_rebalance(frozen_spec_path: Path) -> None:
    plan = _plan(frozen_spec_path, rebalance=False)
    assert plan.ok is False
    assert "FIRST_SESSION_MUST_BE_REBALANCE" in plan.fail_closed_reasons
    assert plan.order_intents == ()


def test_yellow_alert_allows_orders(frozen_spec_path: Path) -> None:
    plan = _plan(
        frozen_spec_path,
        ending_equity_usd=45_000.0,
        settled_cash_usd=45_000.0,
    )
    assert plan.scaling_decision is not None
    assert plan.scaling_decision.action.value == "YELLOW"
    assert "OD12_YELLOW_ALERT" in plan.notices
    assert plan.ok is True
    assert plan.order_intents


def test_pause_new_money_suppresses_risk_buys_but_allows_shy_and_sells(
    frozen_spec_path: Path,
) -> None:
    plan = _plan(
        frozen_spec_path,
        ending_equity_usd=40_000.0,
        settled_cash_usd=40_000.0,
        current_shares={"QLD": 200},
    )
    assert plan.scaling_decision is not None
    assert plan.scaling_decision.action.value == "PAUSE_NEW_MONEY"
    assert "OD12_PAUSE_NEW_MONEY_RISK_BUYS_PAUSED" in plan.notices
    for symbol in ("GLD", "QQQ", "SCHD", "XLK"):
        assert plan.proposals[symbol].suppressed_by_od12 is True
        assert plan.proposals[symbol].final_target_shares == 0
    assert plan.proposals["SHY"].suppressed_by_od12 is False
    assert plan.proposals["SHY"].delta_shares > 0
    assert plan.proposals["QLD"].delta_shares < 0
    sides = {(intent.side, intent.symbol) for intent in plan.order_intents}
    assert ("sell", "QLD") in sides
    assert ("buy", "SHY") in sides
    assert ("buy", "QQQ") not in sides
    assert ("buy", "XLK") not in sides


def test_no_new_risk_never_auto_liquidates(frozen_spec_path: Path) -> None:
    plan = _plan(
        frozen_spec_path,
        ending_equity_usd=35_000.0,
        settled_cash_usd=35_000.0,
        current_shares={"QLD": 200},
    )
    assert plan.scaling_decision is not None
    assert plan.scaling_decision.action.value == "NO_NEW_RISK"
    assert "OD12_NO_NEW_RISK_NO_AUTO_LIQUIDATE" in plan.notices
    assert plan.ok is True
    assert plan.order_intents == ()
    assert plan.proposals == {}


def test_no_new_risk_is_sticky_after_recovery_without_owner_confirmed(
    frozen_spec_path: Path,
) -> None:
    first = _plan(
        frozen_spec_path,
        ending_equity_usd=35_000.0,
        settled_cash_usd=35_000.0,
        current_shares={"QLD": 200},
    )
    assert first.scaling_decision is not None
    assert first.hwm_update is not None
    recovered = _plan(
        frozen_spec_path,
        prior_hwm_state=first.hwm_update.next_state,
        prior_scaling_state=first.scaling_decision.state,
        ending_equity_usd=45_000.0,
        settled_cash_usd=45_000.0,
        current_shares={"QLD": 200},
        owner_confirmed=False,
    )
    assert recovered.scaling_decision is not None
    assert recovered.scaling_decision.action.value == "NO_NEW_RISK"
    assert recovered.order_intents == ()

    confirmed = _plan(
        frozen_spec_path,
        prior_hwm_state=first.hwm_update.next_state,
        prior_scaling_state=first.scaling_decision.state,
        ending_equity_usd=45_000.0,
        settled_cash_usd=45_000.0,
        current_shares={"QLD": 200},
        owner_confirmed=True,
    )
    assert confirmed.scaling_decision is not None
    assert confirmed.scaling_decision.action.value != "NO_NEW_RISK"


def test_infeasible_curve_blocks_all_buys(
    frozen_spec_path: Path,
    frozen_spec,
) -> None:
    infeasible = replace(
        frozen_spec,
        lambda_curve=RiskCurve(
            {block: tuple([0.9] * 20) for block in BLOCK_LENGTHS}
        ),
    )
    plan = _plan(
        frozen_spec_path,
        spec=infeasible,
        spec_path=None,
        current_shares={"QLD": 200},
    )
    assert plan.scaling_decision is not None
    assert plan.scaling_decision.action.value == "NO_NEW_RISK"
    assert plan.order_intents == ()
    assert plan.proposals == {}


# ---------------------------------------------------------------------------
# Settled cash and IBKR PRO_TIERED fees
# ---------------------------------------------------------------------------


def test_settled_cash_cap_never_spends_sell_proceeds(
    frozen_spec_path: Path,
) -> None:
    plan = _plan(
        frozen_spec_path,
        settled_cash_usd=1000.0,
        current_shares={"QLD": 200},
    )
    assert plan.ok is True
    buy_cost = sum(
        proposal.estimated_notional_usd + proposal.estimated_commission_usd
        for proposal in plan.proposals.values()
        if proposal.delta_shares > 0
    )
    assert buy_cost <= 1000.0
    assert plan.projected_settled_cash_usd >= 0.0
    assert plan.projected_settled_cash_usd == pytest.approx(1000.0 - buy_cost)
    assert any(
        proposal.trimmed_for_settled_cash for proposal in plan.proposals.values()
    )
    assert any(intent.side == "sell" for intent in plan.order_intents)


def test_settled_cash_cap_reports_zero_when_cash_binds(
    frozen_spec_path: Path,
) -> None:
    plan = _plan(frozen_spec_path, settled_cash_usd=0.0, current_shares={})
    assert plan.ok is True
    assert plan.projected_settled_cash_usd == pytest.approx(0.0)
    assert all(intent.side == "sell" for intent in plan.order_intents) is True
    assert all(
        proposal.final_target_shares == 0
        for proposal in plan.proposals.values()
    )


def test_limit_buy_cash_cap_uses_ask_price(frozen_spec_path: Path) -> None:
    plan = _plan(
        frozen_spec_path,
        settled_cash_usd=28.28,
        order_type="limit",
        quotes=_quotes(SCHD=V2QuoteSnapshot("SCHD", 27.99, 28.02)),
    )
    assert plan.ok is True
    assert plan.proposals["SCHD"].final_target_shares == 0
    buy_intents = [intent for intent in plan.order_intents if intent.side == "buy"]
    assert all(intent.symbol != "SCHD" for intent in buy_intents)
    limit_buy_cost = sum(
        intent.quantity * intent.limit_price
        + estimate_ibkr_commission_usd(int(intent.quantity), intent.limit_price)
        for intent in buy_intents
    )
    assert limit_buy_cost <= 28.28
    assert plan.projected_settled_cash_usd == pytest.approx(28.28 - limit_buy_cost)


# ---------------------------------------------------------------------------
# V7 gating through the planner
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("quotes", "expected_reason"),
    [
        (None, "MISSING_V7_QUOTES"),
        (
            {"QLD": V2QuoteSnapshot("QLD", 106.0, 105.0)},
            "CROSSED_QUOTE_QLD",
        ),
        (
            {"QQQ": V2QuoteSnapshot("QQQ", 500.0, 520.0)},
            "V7_ABNORMAL_SPREAD_QQQ",
        ),
    ],
)
def test_v7_trips_suppress_buys_and_keep_sells(
    frozen_spec_path: Path,
    quotes: object,
    expected_reason: str,
) -> None:
    plan = _plan(
        frozen_spec_path,
        quotes=quotes,
        current_shares={"QLD": 200},
    )
    assert plan.v7_spread_collar_tripped is True
    assert expected_reason in plan.v7_spread_reasons
    assert plan.ok is False
    assert plan.promotion_paused is True
    assert any(intent.side == "sell" for intent in plan.order_intents)
    assert all(intent.side == "sell" for intent in plan.order_intents)
    assert any(
        proposal.suppressed_by_v7 for proposal in plan.proposals.values()
    )


# ---------------------------------------------------------------------------
# Fail-closed planner inputs
# ---------------------------------------------------------------------------


def test_invalid_config_returns_config_failure() -> None:
    plan = _plan(
        Path("/nonexistent/v2.json"),
        config=_config(live_enabled=True),
    )
    assert plan.config_valid is False
    assert "LIVE_MUST_REMAIN_OFF" in plan.config_errors
    assert plan.ok is False
    assert plan.order_intents == ()


def test_nonzero_external_reserve_fails_closed(frozen_spec_path: Path) -> None:
    state = replace(_hwm(), external_reserve_h_usd=1.0)
    plan = _plan(frozen_spec_path, prior_hwm_state=state)
    assert plan.ok is False
    assert "EXTERNAL_RESERVE_H_MUST_BE_ZERO" in plan.fail_closed_reasons
    assert plan.order_intents == ()


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"ending_equity_usd": 0.0}, "INVALID_ENDING_EQUITY_USD"),
        ({"settled_cash_usd": -1.0}, "INVALID_SETTLED_CASH_USD"),
        ({"order_type": "stop"}, "INVALID_ORDER_TYPE"),
        ({"current_shares": {"QLD": -1}}, "INVALID_CURRENT_SHARES_QLD"),
        ({"current_shares": {"QLD": 1.5}}, "INVALID_CURRENT_SHARES_QLD"),
        ({"current_shares": {"QLD": True}}, "INVALID_CURRENT_SHARES_QLD"),
    ],
)
def test_invalid_inputs_fail_closed(
    frozen_spec_path: Path,
    overrides: dict[str, object],
    reason: str,
) -> None:
    plan = _plan(frozen_spec_path, **overrides)
    assert plan.ok is False
    assert reason in plan.fail_closed_reasons
    assert plan.order_intents == ()


def test_missing_price_fails_closed(frozen_spec_path: Path) -> None:
    prices = _prices()
    prices.pop("QQQ")
    plan = _plan(frozen_spec_path, prices_usd=prices)
    assert plan.ok is False
    assert "INVALID_PRICE_QQQ" in plan.fail_closed_reasons
    assert plan.order_intents == ()


def test_lowercase_current_shares_produce_one_net_sell(
    frozen_spec_path: Path,
) -> None:
    prices = _prices()
    prices.pop("QLD")
    prices["qld"] = 105.0
    plan = _plan(
        frozen_spec_path,
        current_shares={"qld": 100},
        prices_usd=prices,
    )
    assert plan.ok is True
    qld_orders = [intent for intent in plan.order_intents if intent.symbol == "QLD"]
    assert [(intent.side, intent.quantity) for intent in qld_orders] == [("sell", 25.0)]
    assert plan.proposals["QLD"].delta_shares == -25


def test_duplicate_normalized_current_shares_fail_closed(
    frozen_spec_path: Path,
) -> None:
    plan = _plan(
        frozen_spec_path,
        current_shares={"qld": 50, "QLD": 50},
    )
    assert plan.ok is False
    assert "DUPLICATE_CURRENT_SHARES_QLD" in plan.fail_closed_reasons
    assert plan.order_intents == ()


def test_duplicate_normalized_prices_fail_closed(frozen_spec_path: Path) -> None:
    prices = _prices()
    prices["qld"] = 105.0
    plan = _plan(frozen_spec_path, prices_usd=prices)
    assert plan.ok is False
    assert "DUPLICATE_PRICE_QLD" in plan.fail_closed_reasons
    assert plan.order_intents == ()


def test_invalid_signal_fails_closed(frozen_spec_path: Path) -> None:
    returns = _returns()
    returns.pop("IEF")
    plan = _plan(frozen_spec_path, monthly_total_returns=returns)
    assert plan.ok is False
    assert "MISSING_MONTHLY_RETURNS_IEF" in plan.fail_closed_reasons
    assert plan.order_intents == ()


def test_hwm_mid_session_flow_without_pre_flow_valuation_fails_closed(
    frozen_spec_path: Path,
) -> None:
    plan = _plan(
        frozen_spec_path,
        flows=(ExternalCashFlow(amount_usd=1000.0, is_end_of_session=False),),
    )
    assert plan.ok is False
    assert "O1_MISSING_PRE_FLOW_VALUATION_FAIL_CLOSED" in plan.fail_closed_reasons
    assert plan.order_intents == ()


def test_cost_drift_breach_pauses_promotion_but_keeps_plan_ok(
    frozen_spec_path: Path,
) -> None:
    fills = [
        FillCostObservation(
            session_date=date(2026, 12, 8),
            symbol="QLD",
            side="BUY",
            filled_qty=10.0,
            model_price=100.0,
            fill_price=101.0,
            model_commission_usd=1.0,
            actual_commission_usd=3.0,
        )
    ] * 5
    plan = _plan(
        frozen_spec_path,
        fill_observations=fills,
        cost_drift_config=ExecutionCostDriftConfig(min_sample_count=5),
    )
    assert plan.ok is True
    assert plan.cost_drift is not None
    assert plan.cost_drift.pause_promotion is True
    assert plan.promotion_paused is True


def test_twr_ladder_is_optional(frozen_spec_path: Path) -> None:
    observations = [
        NavCashFlowObservation(date(2026, 12, 7), 50_000.0),
        NavCashFlowObservation(date(2026, 12, 8), 50_500.0),
    ]
    plan = _plan(frozen_spec_path, nav_observations=observations)
    assert plan.twr_ladder is not None
    assert plan.twr_ladder.ending_nav_usd == pytest.approx(50_500.0)


# ---------------------------------------------------------------------------
# HB1 pre-submit guard composition and execution
# ---------------------------------------------------------------------------


def test_dry_run_never_touches_delegate(frozen_spec_path: Path) -> None:
    result, delegate = _execute(
        frozen_spec_path,
        config=_config(),
        current_shares={},
    )
    assert result.plan.order_intents
    assert result.orders_placed == 0
    assert result.submitted_reports == ()
    assert delegate.submitted == []
    assert result.ok is True


def test_paper_switch_off_blocks_execution(frozen_spec_path: Path) -> None:
    config = _config(dry_run_only=False, paper_enabled=False)
    result, delegate = _execute(
        frozen_spec_path,
        config=config,
        current_shares={},
    )
    assert result.plan.order_intents
    assert result.orders_placed == 0
    assert delegate.submitted == []
    assert result.ok is False
    assert result.blocked_decisions
    assert "PAPER_SWITCH_OFF" in result.blocked_decisions[0].reason_codes


def test_active_paper_sells_then_buys_reach_delegate(
    frozen_spec_path: Path,
) -> None:
    result, delegate = _execute(
        frozen_spec_path,
        config=_active_config(),
        current_shares={"QLD": 100},
        paper_positions=PaperPositionSnapshot(
            observed_at=NOW,
            positions={"QLD": 100.0},
        ),
    )
    assert result.ok is True
    assert result.orders_placed == len(result.plan.order_intents) > 0
    assert result.blocked_decisions == ()
    assert result.session_rejected_reasons == ()
    assert [order.side for order in delegate.submitted] == [
        intent.side for intent in result.plan.order_intents
    ]
    assert delegate.submitted[0].side == "sell"
    assert all(order.account_id == PAPER_ACCOUNT for order in delegate.submitted)
    assert all(float(order.quantity).is_integer() for order in delegate.submitted)
    assert all(order.time_in_force == "DAY" for order in delegate.submitted)


def test_central_halt_blocks_all_submissions(frozen_spec_path: Path) -> None:
    result, delegate = _execute(
        frozen_spec_path,
        config=_active_config(),
        current_shares={},
        marker=build_halt_marker(
            halted=True,
            reason="TEST_HALT",
            updated_at=NOW - timedelta(minutes=1),
        ),
    )
    assert result.orders_placed == 0
    assert delegate.submitted == []
    assert result.ok is False
    assert any(
        reason.startswith("CENTRAL_HALT:")
        for decision in result.blocked_decisions
        for reason in decision.reason_codes
    )


def test_unhealthy_heartbeat_blocks_all_submissions(
    frozen_spec_path: Path,
) -> None:
    observations = [
        _observation(source, status="error")
        for source in ("ibkr_gateway", "market_data", "vps_probe")
    ]
    result, delegate = _execute(
        frozen_spec_path,
        config=_active_config(),
        current_shares={},
        observations=observations,
    )
    assert result.orders_placed == 0
    assert delegate.submitted == []
    assert result.ok is False
    assert any(
        reason.startswith("BROKER_HEARTBEAT:")
        for decision in result.blocked_decisions
        for reason in decision.reason_codes
    )


def test_outside_regular_session_is_rejected(frozen_spec_path: Path) -> None:
    result, delegate = _execute(
        frozen_spec_path,
        config=_active_config(),
        current_shares={},
        now=OUTSIDE_SESSION,
    )
    assert result.orders_placed == 0
    assert delegate.submitted == []
    assert result.ok is False
    assert "FUSE_SESSION_BLOCKED" in result.session_rejected_reasons


def test_unproven_paper_sell_aborts_before_buys(frozen_spec_path: Path) -> None:
    result, delegate = _execute(
        frozen_spec_path,
        config=_active_config(),
        current_shares={"QLD": 100},
        paper_positions=None,
    )
    assert result.plan.order_intents
    assert result.plan.order_intents[0].side == "sell"
    assert result.orders_placed == 0
    assert delegate.submitted == []
    assert result.ok is False
    assert result.blocked_decisions
    assert "PAPER_SELL_REDUCTION_UNPROVEN" in result.blocked_decisions[0].reason_codes


def test_rejected_sell_is_not_counted_and_aborts_before_buys(
    frozen_spec_path: Path,
) -> None:
    result, delegate = _execute(
        frozen_spec_path,
        config=_active_config(),
        delegate=_RejectFirstDelegate(),
        current_shares={"QLD": 100},
        paper_positions=PaperPositionSnapshot(
            observed_at=NOW,
            positions={"QLD": 100.0},
        ),
    )
    assert result.plan.order_intents[0].side == "sell"
    assert any(intent.side == "buy" for intent in result.plan.order_intents)
    assert len(delegate.submitted) == 1
    assert delegate.submitted[0].side == "sell"
    assert result.submitted_reports == ()
    assert result.orders_placed == 0
    assert len(result.rejected_reports) == 1
    assert result.rejected_reports[0].status == "rejected"
    assert result.rejected_reports[0].broker_order_id is None
    assert result.ok is False


def test_reusable_guarded_port_preserves_sell_reservations(
    frozen_spec_path: Path,
) -> None:
    snapshot = PaperPositionSnapshot(observed_at=NOW, positions={"SPY": 75.0})
    probe = _plan(
        frozen_spec_path,
        config=_active_config(),
        current_shares={"SPY": 75},
    )
    assert probe.scaling_decision is not None
    delegate = _Delegate()
    port = _persistent_guard(
        frozen_spec_path,
        delegate,
        snapshot=snapshot,
        decision=probe.scaling_decision,
    )

    cycle_params: dict[str, object] = {
        "config": _active_config(),
        "prior_hwm_state": _hwm(),
        "prior_scaling_state": None,
        "prior_net_deposits_usd": 50_000.0,
        "ending_equity_usd": 50_000.0,
        "settled_cash_usd": 50_000.0,
        "monthly_total_returns": _returns(),
        "spy_daily_closes": _spy_closes(),
        "prior_regime_risk_on": True,
        "prices_usd": _prices(),
        "current_shares": {"SPY": 75},
        "quotes": _quotes(),
        "spec_path": frozen_spec_path,
        "guarded_port": port,
    }
    results = [
        execute_v2_paper_cycle(**cycle_params)  # type: ignore[arg-type]
        for _ in range(2)
    ]

    spy_sells = [
        order
        for order in delegate.submitted
        if order.side == "sell" and order.symbol == "SPY"
    ]
    assert sum(int(order.quantity) for order in spy_sells) == 75
    assert any(
        "PAPER_SELL_REDUCTION_UNPROVEN" in decision.reason_codes
        for decision in results[1].blocked_decisions
    )


def test_execution_runner_reuses_one_guarded_port_across_cycles(
    frozen_spec_path: Path,
) -> None:
    snapshot = PaperPositionSnapshot(observed_at=NOW, positions={"SPY": 75.0})
    delegate = _Delegate()
    runner = V2PaperExecutionRunner(
        config=_active_config(),
        delegate=delegate,
        load_halt_marker=_loader(_clear_marker()),
        load_heartbeat_observations=_loader(_healthy_observations()),
        load_paper_positions=_loader(snapshot),
        spec_path=frozen_spec_path,
        now=_Clock(NOW),
    )
    assert runner.guarded_port is not None

    cycle_params: dict[str, object] = {
        "prior_hwm_state": _hwm(),
        "prior_scaling_state": None,
        "prior_net_deposits_usd": 50_000.0,
        "ending_equity_usd": 50_000.0,
        "settled_cash_usd": 50_000.0,
        "monthly_total_returns": _returns(),
        "spy_daily_closes": _spy_closes(),
        "prior_regime_risk_on": True,
        "prices_usd": _prices(),
        "current_shares": {"SPY": 75},
        "quotes": _quotes(),
    }
    first = runner.run_cycle(**cycle_params)  # type: ignore[arg-type]
    second = runner.run_cycle(**cycle_params)  # type: ignore[arg-type]

    spy_sells = [
        order
        for order in delegate.submitted
        if order.side == "sell" and order.symbol == "SPY"
    ]
    assert sum(int(order.quantity) for order in spy_sells) == 75
    assert any(
        "PAPER_SELL_REDUCTION_UNPROVEN" in decision.reason_codes
        for decision in second.blocked_decisions
    )
    assert first.plan.scaling_decision is not None
    assert runner._latest_scaling_decision is second.plan.scaling_decision


def test_execute_rejects_mismatched_guarded_port(
    frozen_spec_path: Path,
) -> None:
    snapshot = PaperPositionSnapshot(observed_at=NOW, positions={"SPY": 75.0})
    probe = _plan(
        frozen_spec_path,
        config=_active_config(),
        current_shares={"SPY": 75},
    )
    assert probe.scaling_decision is not None
    mismatched_delegate = _Delegate()
    port = _persistent_guard(
        frozen_spec_path,
        mismatched_delegate,
        snapshot=snapshot,
        decision=probe.scaling_decision,
        config=_active_config(service_name="ibkr-v2-paper-other"),
    )
    result, delegate = _execute(
        frozen_spec_path,
        config=_active_config(),
        delegate=mismatched_delegate,
        current_shares={"SPY": 75},
        guarded_port=port,
    )
    assert mismatched_delegate.submitted == []
    assert delegate is mismatched_delegate
    assert result.orders_placed == 0
    assert result.ok is False
    assert "GUARD_PORT_CONFIG_MISMATCH" in result.session_rejected_reasons


def test_execute_rejects_mismatched_guarded_port_on_empty_plan(
    frozen_spec_path: Path,
) -> None:
    snapshot = PaperPositionSnapshot(observed_at=NOW, positions={})
    probe = _plan(
        frozen_spec_path,
        config=_active_config(),
        settled_cash_usd=0.0,
        current_shares={},
    )
    assert probe.scaling_decision is not None
    mismatched_delegate = _Delegate()
    port = _persistent_guard(
        frozen_spec_path,
        mismatched_delegate,
        snapshot=snapshot,
        decision=probe.scaling_decision,
        config=_active_config(service_name="ibkr-v2-paper-other"),
    )
    result, delegate = _execute(
        frozen_spec_path,
        config=_active_config(),
        delegate=mismatched_delegate,
        settled_cash_usd=0.0,
        current_shares={},
        guarded_port=port,
    )
    assert result.plan.ok is True
    assert result.plan.order_intents == ()
    assert mismatched_delegate.submitted == []
    assert delegate is mismatched_delegate
    assert result.orders_placed == 0
    assert result.ok is False
    assert "GUARD_PORT_CONFIG_MISMATCH" in result.session_rejected_reasons


def test_execute_rejects_reused_guard_without_session_guard(
    frozen_spec_path: Path,
) -> None:
    raw_delegate = _Delegate()
    resolved = resolve_v2_paper_spec(spec_path=frozen_spec_path, allow_draft=False)
    guard_config = _active_config().to_pre_submit_guard_config(
        defensive_symbols=frozenset({resolved.policy.cash_proxy})
    )
    raw_port = V2PreSubmitGuardedExecutionPort(
        raw_delegate,
        config=guard_config,
        load_halt_marker=_loader(_clear_marker(OUTSIDE_SESSION)),
        load_heartbeat_observations=_loader(_healthy_observations(OUTSIDE_SESSION)),
        load_capital_scaling_decision=_loader(None),
        now=_Clock(OUTSIDE_SESSION),
    )
    result, delegate = _execute(
        frozen_spec_path,
        config=_active_config(),
        delegate=raw_delegate,
        current_shares={"SPY": 75},
        now=OUTSIDE_SESSION,
        guarded_port=raw_port,
    )
    assert result.plan.ok is True
    assert result.plan.order_intents
    assert delegate is raw_delegate
    assert raw_delegate.submitted == []
    assert result.orders_placed == 0
    assert result.ok is False
    assert "GUARD_PORT_MISSING_SESSION_GUARD" in result.session_rejected_reasons


def test_execute_reused_guard_missing_spec_path_fails_closed(
    frozen_spec_path: Path,
    tmp_path: Path,
) -> None:
    snapshot = PaperPositionSnapshot(observed_at=NOW, positions={"SPY": 75.0})
    probe = _plan(
        frozen_spec_path,
        config=_active_config(),
        current_shares={"SPY": 75},
    )
    assert probe.scaling_decision is not None
    reused_delegate = _Delegate()
    port = _persistent_guard(
        frozen_spec_path,
        reused_delegate,
        snapshot=snapshot,
        decision=probe.scaling_decision,
        config=_active_config(),
    )
    missing_spec_path = tmp_path / "does_not_exist_v2_policy.json"
    result, delegate = _execute(
        missing_spec_path,
        config=_active_config(),
        delegate=reused_delegate,
        current_shares={"SPY": 75},
        guarded_port=port,
    )
    assert delegate is reused_delegate
    assert reused_delegate.submitted == []
    assert result.plan.ok is False
    assert "V2_SPEC_LOAD_FAILED" in result.plan.fail_closed_reasons
    assert result.orders_placed == 0
    assert result.ok is False
    assert "V2_SPEC_LOAD_FAILED" in result.session_rejected_reasons


def test_execute_reused_guard_invalid_config_fails_closed(
    frozen_spec_path: Path,
) -> None:
    snapshot = PaperPositionSnapshot(observed_at=NOW, positions={"SPY": 75.0})
    probe = _plan(
        frozen_spec_path,
        config=_active_config(),
        current_shares={"SPY": 75},
    )
    assert probe.scaling_decision is not None
    reused_delegate = _Delegate()
    port = _persistent_guard(
        frozen_spec_path,
        reused_delegate,
        snapshot=snapshot,
        decision=probe.scaling_decision,
        config=_active_config(),
    )
    result, delegate = _execute(
        frozen_spec_path,
        config=_active_config(max_half_spread_bps=0.0),
        delegate=reused_delegate,
        current_shares={"SPY": 75},
        guarded_port=port,
    )
    assert delegate is reused_delegate
    assert reused_delegate.submitted == []
    assert result.plan.ok is False
    assert "INVALID_MAX_HALF_SPREAD_BPS" in result.plan.fail_closed_reasons
    assert result.orders_placed == 0
    assert result.ok is False
    assert "INVALID_MAX_HALF_SPREAD_BPS" in result.session_rejected_reasons


def test_execution_runner_reserves_buys_across_repeated_cash_only_cycles(
    frozen_spec_path: Path,
) -> None:
    delegate = _Delegate()
    current_snapshot = [PaperPositionSnapshot(observed_at=NOW, positions={})]
    runner = V2PaperExecutionRunner(
        config=_active_config(),
        delegate=delegate,
        load_halt_marker=_loader(_clear_marker()),
        load_heartbeat_observations=_loader(_healthy_observations()),
        load_paper_positions=lambda: current_snapshot[0],
        spec_path=frozen_spec_path,
        now=_Clock(NOW),
    )
    cycle_params = {
        "prior_hwm_state": _hwm(),
        "prior_scaling_state": None,
        "prior_net_deposits_usd": 50_000.0,
        "ending_equity_usd": 50_000.0,
        "settled_cash_usd": 50_000.0,
        "monthly_total_returns": _returns(),
        "spy_daily_closes": _spy_closes(),
        "prior_regime_risk_on": True,
        "prices_usd": _prices(),
        "current_shares": {},
        "quotes": _quotes(),
    }
    first = runner.run_cycle(**cycle_params)  # type: ignore[arg-type]
    assert first.ok is True
    assert first.orders_placed > 0
    first_order_count = len(delegate.submitted)
    assert first_order_count == first.orders_placed

    # Re-running against the same unreconciled cash-only snapshot must not duplicate buys.
    second = runner.run_cycle(**cycle_params)  # type: ignore[arg-type]
    assert second.orders_placed == 0
    assert len(delegate.submitted) == first_order_count

    # A working order visible in reconciled_order_ids without filled positions
    # must NOT clear the cash reservation.
    reconciled_ids = frozenset(
        str(report.broker_order_id)
        for report in first.submitted_reports
        if report.broker_order_id
    )
    current_snapshot[0] = PaperPositionSnapshot(
        observed_at=NOW + timedelta(minutes=1),
        positions={},
        reconciled_order_ids=reconciled_ids,
    )
    working_retry = runner.run_cycle(**cycle_params)  # type: ignore[arg-type]
    assert working_retry.orders_placed == 0
    assert len(delegate.submitted) == first_order_count
    assert len(runner._buy_reservations) == first_order_count

    # Once both snapshot.positions and current_shares reflect the fills,
    # the reservations clear.
    filled_positions = {
        order.symbol: int(round(order.quantity)) for order in delegate.submitted
    }
    current_snapshot[0] = PaperPositionSnapshot(
        observed_at=NOW + timedelta(minutes=2),
        positions={sym: float(qty) for sym, qty in filled_positions.items()},
        reconciled_order_ids=reconciled_ids,
    )
    assert runner._effective_settled_cash_for_cycle(
        50_000.0,
        current_shares=filled_positions,
    ) == pytest.approx(50_000.0)
    assert runner._buy_reservations == []


def test_execution_runner_retains_buy_reservation_on_indeterminate_status(
    frozen_spec_path: Path,
) -> None:
    class _UnknownStatusOnceDelegate(_Delegate):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def submit_order(self, intent: OrderIntent) -> ExecutionReport:
            self.calls += 1
            if self.calls == 1:
                return ExecutionReport(
                    symbol=intent.symbol,
                    side=intent.side,
                    quantity=intent.quantity,
                    status="unknown",
                    broker_order_id=None,
                    filled_quantity=0.0,
                )
            return super().submit_order(intent)

    delegate = _UnknownStatusOnceDelegate()
    snapshot = PaperPositionSnapshot(observed_at=NOW, positions={})
    runner = V2PaperExecutionRunner(
        config=_active_config(),
        delegate=delegate,
        load_halt_marker=_loader(_clear_marker()),
        load_heartbeat_observations=_loader(_healthy_observations()),
        load_paper_positions=_loader(snapshot),
        spec_path=frozen_spec_path,
        now=_Clock(NOW),
    )
    cycle_params = {
        "prior_hwm_state": _hwm(),
        "prior_scaling_state": None,
        "prior_net_deposits_usd": 50_000.0,
        "ending_equity_usd": 50_000.0,
        "settled_cash_usd": 50_000.0,
        "monthly_total_returns": _returns(),
        "spy_daily_closes": _spy_closes(),
        "prior_regime_risk_on": True,
        "prices_usd": _prices(),
        "current_shares": {},
        "quotes": _quotes(),
    }
    first = runner.run_cycle(**cycle_params)  # type: ignore[arg-type]
    assert first.ok is False
    assert first.orders_placed == 0
    assert len(first.rejected_reports) == 1
    assert delegate.calls == 1

    retry = runner.run_cycle(**cycle_params)  # type: ignore[arg-type]
    assert retry.ok is False
    assert retry.orders_placed == 0
    assert "PENDING_UNKNOWN_BUY_OUTCOME" in retry.session_rejected_reasons
    assert delegate.calls == 1


def test_execution_runner_reconciles_overlapping_buys_cumulatively(
    frozen_spec_path: Path,
) -> None:
    from interactive_brokers_platform.application.v2_paper_service import (
        _PaperBuyReservation,
    )

    delegate = _Delegate()
    current_snapshot = [PaperPositionSnapshot(observed_at=NOW, positions={})]
    runner = V2PaperExecutionRunner(
        config=_active_config(),
        delegate=delegate,
        load_halt_marker=_loader(_clear_marker()),
        load_heartbeat_observations=_loader(_healthy_observations()),
        load_paper_positions=lambda: current_snapshot[0],
        spec_path=frozen_spec_path,
        now=_Clock(NOW),
    )
    runner._buy_reservations = [
        _PaperBuyReservation(
            symbol="QQQ",
            quantity=5,
            reserved_cash_usd=2_500.0,
            baseline_shares=0,
            broker_order_id="BUY-1",
        ),
        _PaperBuyReservation(
            symbol="QQQ",
            quantity=5,
            reserved_cash_usd=2_500.0,
            baseline_shares=0,
            broker_order_id="BUY-2",
        ),
    ]
    # Only 5 shares filled while both IDs are visible: aggregate holdings cannot
    # distinguish which order filled, so both reservations keep their identity.
    current_snapshot[0] = PaperPositionSnapshot(
        observed_at=NOW + timedelta(minutes=1),
        positions={"QQQ": 5.0},
        reconciled_order_ids=frozenset({"BUY-1", "BUY-2"}),
    )
    effective_after_first = runner._effective_settled_cash_for_cycle(
        10_000.0,
        current_shares={"QQQ": 5},
    )
    assert len(runner._buy_reservations) == 2
    assert effective_after_first == pytest.approx(5_000.0)

    # If BUY-1 then cancels unfilled (because BUY-2 was the one that filled),
    # BUY-1 is still attributable and releasing it lets BUY-2 clear on the 5
    # shares already held.
    assert runner.reconcile_terminal_buy_order(
        "BUY-1",
        terminal_status="cancelled",
        filled_quantity=0,
    ) is True
    assert runner._effective_settled_cash_for_cycle(
        10_000.0,
        current_shares={"QQQ": 5},
    ) == pytest.approx(10_000.0)
    assert runner._buy_reservations == []

    # When both 5-share orders fill (10 shares total), both clear together.
    runner._buy_reservations = [
        _PaperBuyReservation(
            symbol="QQQ",
            quantity=5,
            reserved_cash_usd=2_500.0,
            baseline_shares=0,
            broker_order_id="BUY-1B",
        ),
        _PaperBuyReservation(
            symbol="QQQ",
            quantity=5,
            reserved_cash_usd=2_500.0,
            baseline_shares=0,
            broker_order_id="BUY-2B",
        ),
    ]
    current_snapshot[0] = PaperPositionSnapshot(
        observed_at=NOW + timedelta(minutes=2),
        positions={"QQQ": 10.0},
        reconciled_order_ids=frozenset({"BUY-1B", "BUY-2B"}),
    )
    assert runner._effective_settled_cash_for_cycle(
        10_000.0,
        current_shares={"QQQ": 10},
    ) == pytest.approx(10_000.0)
    assert runner._buy_reservations == []

    # Partial-fill overlap: 5 shares from baseline=0 followed by 3 shares from
    # baseline=2 produces 8 total shares (not 10).
    runner._buy_reservations = [
        _PaperBuyReservation(
            symbol="QQQ",
            quantity=5,
            reserved_cash_usd=2_500.0,
            baseline_shares=0,
            broker_order_id="BUY-3",
        ),
        _PaperBuyReservation(
            symbol="QQQ",
            quantity=3,
            reserved_cash_usd=1_500.0,
            baseline_shares=2,
            broker_order_id="BUY-4",
        ),
    ]
    current_snapshot[0] = PaperPositionSnapshot(
        observed_at=NOW + timedelta(minutes=3),
        positions={"QQQ": 8.0},
        reconciled_order_ids=frozenset({"BUY-3", "BUY-4"}),
    )
    assert runner._effective_settled_cash_for_cycle(
        10_000.0,
        current_shares={"QQQ": 8},
    ) == pytest.approx(10_000.0)
    assert runner._buy_reservations == []

    # Reverse-order reconciliation: if BUY-6 appears in reconciled_order_ids
    # before BUY-5, neither clears prematurely and BUY-5's baseline is untouched;
    # once both reconcile at 8 shares, both clear cleanly.
    runner._buy_reservations = [
        _PaperBuyReservation(
            symbol="QQQ",
            quantity=5,
            reserved_cash_usd=2_500.0,
            baseline_shares=0,
            broker_order_id="BUY-5",
        ),
        _PaperBuyReservation(
            symbol="QQQ",
            quantity=3,
            reserved_cash_usd=1_500.0,
            baseline_shares=2,
            broker_order_id="BUY-6",
        ),
    ]
    current_snapshot[0] = PaperPositionSnapshot(
        observed_at=NOW + timedelta(minutes=4),
        positions={"QQQ": 5.0},
        reconciled_order_ids=frozenset({"BUY-6"}),
    )
    assert runner._effective_settled_cash_for_cycle(
        10_000.0,
        current_shares={"QQQ": 5},
    ) == pytest.approx(6_000.0)
    assert len(runner._buy_reservations) == 2
    assert runner._buy_reservations[0].baseline_shares == 0

    current_snapshot[0] = PaperPositionSnapshot(
        observed_at=NOW + timedelta(minutes=5),
        positions={"QQQ": 8.0},
        reconciled_order_ids=frozenset({"BUY-5", "BUY-6"}),
    )
    assert runner._effective_settled_cash_for_cycle(
        10_000.0,
        current_shares={"QQQ": 8},
    ) == pytest.approx(10_000.0)
    assert runner._buy_reservations == []


def test_execution_runner_reconciles_cancelled_buy_terminal_outcome(
    frozen_spec_path: Path,
) -> None:
    delegate = _Delegate()
    snapshot = PaperPositionSnapshot(observed_at=NOW, positions={})
    runner = V2PaperExecutionRunner(
        config=_active_config(),
        delegate=delegate,
        load_halt_marker=_loader(_clear_marker()),
        load_heartbeat_observations=_loader(_healthy_observations()),
        load_paper_positions=_loader(snapshot),
        spec_path=frozen_spec_path,
        now=_Clock(NOW),
    )
    cycle_params = {
        "prior_hwm_state": _hwm(),
        "prior_scaling_state": None,
        "prior_net_deposits_usd": 50_000.0,
        "ending_equity_usd": 50_000.0,
        "settled_cash_usd": 50_000.0,
        "monthly_total_returns": _returns(),
        "spy_daily_closes": _spy_closes(),
        "prior_regime_risk_on": True,
        "prices_usd": _prices(),
        "current_shares": {},
        "quotes": _quotes(),
    }
    first = runner.run_cycle(**cycle_params)  # type: ignore[arg-type]
    assert first.orders_placed > 0
    order_ids = [
        str(report.broker_order_id)
        for report in first.submitted_reports
        if report.broker_order_id
    ]
    assert order_ids

    with pytest.raises(ValueError, match="NON_TERMINAL_BUY_STATUS"):
        runner.reconcile_terminal_buy_order(order_ids[0], terminal_status="submitted")

    for order_id in order_ids:
        assert runner.reconcile_terminal_buy_order(
            order_id,
            terminal_status="cancelled",
            filled_quantity=0,
        ) is True
    assert runner._buy_reservations == []
    assert runner._effective_settled_cash_for_cycle(
        50_000.0,
        current_shares={},
    ) == pytest.approx(50_000.0)


def test_execution_runner_accounts_for_intervening_sells_and_terminal_fill(
    frozen_spec_path: Path,
) -> None:
    from interactive_brokers_platform.application.v2_paper_service import (
        _PaperBuyReservation,
    )

    delegate = _Delegate()
    current_snapshot = [
        PaperPositionSnapshot(observed_at=NOW, positions={"SPY": 5.0})
    ]
    runner = V2PaperExecutionRunner(
        config=_active_config(),
        delegate=delegate,
        load_halt_marker=_loader(_clear_marker()),
        load_heartbeat_observations=_loader(_healthy_observations()),
        load_paper_positions=lambda: current_snapshot[0],
        spec_path=frozen_spec_path,
        now=_Clock(NOW),
    )
    # 10-share buy from baseline=0 partially filled 5 shares; an intervening
    # sell disposes of those 5 shares, then the remaining 5 shares fill so net
    # holdings finish at 5 shares.
    runner._buy_reservations = [
        _PaperBuyReservation(
            symbol="SPY",
            quantity=10,
            reserved_cash_usd=5_000.0,
            baseline_shares=0,
            broker_order_id="BUY-SPY-10",
        )
    ]
    runner._record_intervening_sell(symbol="SPY", quantity=5)
    current_snapshot[0] = PaperPositionSnapshot(
        observed_at=NOW + timedelta(minutes=1),
        positions={"SPY": 5.0},
        reconciled_order_ids=frozenset({"BUY-SPY-10"}),
    )
    assert runner._effective_settled_cash_for_cycle(
        10_000.0,
        current_shares={"SPY": 5},
    ) == pytest.approx(10_000.0)
    assert runner._buy_reservations == []

    # Explicit terminal filled reconciliation also releases a completed buy
    # (and rejects under-filled counts).
    runner._buy_reservations = [
        _PaperBuyReservation(
            symbol="QQQ",
            quantity=10,
            reserved_cash_usd=5_000.0,
            baseline_shares=0,
            broker_order_id="BUY-QQQ-10",
        )
    ]
    with pytest.raises(ValueError, match="FILLED_QUANTITY_BELOW_RESERVED_QUANTITY"):
        runner.reconcile_terminal_buy_order(
            "BUY-QQQ-10",
            terminal_status="filled",
            filled_quantity=5,
        )
    assert runner.reconcile_terminal_buy_order(
        "BUY-QQQ-10",
        terminal_status="filled",
        filled_quantity=10,
    ) is True
    assert runner._buy_reservations == []


def test_execution_runner_retains_unknown_buy_outcome_across_retry(
    frozen_spec_path: Path,
) -> None:
    class _TimeoutOnceDelegate(_Delegate):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def submit_order(self, intent: OrderIntent) -> ExecutionReport:
            self.calls += 1
            if self.calls == 1:
                raise TimeoutError("broker timeout after send")
            return super().submit_order(intent)

    delegate = _TimeoutOnceDelegate()
    snapshot = PaperPositionSnapshot(observed_at=NOW, positions={})
    runner = V2PaperExecutionRunner(
        config=_active_config(),
        delegate=delegate,
        load_halt_marker=_loader(_clear_marker()),
        load_heartbeat_observations=_loader(_healthy_observations()),
        load_paper_positions=_loader(snapshot),
        spec_path=frozen_spec_path,
        now=_Clock(NOW),
    )
    cycle_params = {
        "prior_hwm_state": _hwm(),
        "prior_scaling_state": None,
        "prior_net_deposits_usd": 50_000.0,
        "ending_equity_usd": 50_000.0,
        "settled_cash_usd": 50_000.0,
        "monthly_total_returns": _returns(),
        "spy_daily_closes": _spy_closes(),
        "prior_regime_risk_on": True,
        "prices_usd": _prices(),
        "current_shares": {},
        "quotes": _quotes(),
    }
    with pytest.raises(TimeoutError):
        runner.run_cycle(**cycle_params)  # type: ignore[arg-type]
    assert delegate.calls == 1

    retry = runner.run_cycle(**cycle_params)  # type: ignore[arg-type]
    assert retry.ok is False
    assert retry.orders_placed == 0
    assert "PENDING_UNKNOWN_BUY_OUTCOME" in retry.session_rejected_reasons
    assert delegate.calls == 1


def test_execution_runner_serializes_overlapping_cycles_and_enforces_cash_budget(
    frozen_spec_path: Path,
) -> None:
    import threading

    started_first = threading.Event()
    release_first = threading.Event()

    class _SlowFirstDelegate(_Delegate):
        def submit_order(self, intent: OrderIntent) -> ExecutionReport:
            if not started_first.is_set():
                started_first.set()
                release_first.wait(timeout=2.0)
            return super().submit_order(intent)

    delegate = _SlowFirstDelegate()
    snapshot = PaperPositionSnapshot(observed_at=NOW, positions={})
    runner = V2PaperExecutionRunner(
        config=_active_config(),
        delegate=delegate,
        load_halt_marker=_loader(_clear_marker()),
        load_heartbeat_observations=_loader(_healthy_observations()),
        load_paper_positions=_loader(snapshot),
        spec_path=frozen_spec_path,
        now=_Clock(NOW),
    )
    cycle_params = {
        "prior_hwm_state": _hwm(),
        "prior_scaling_state": None,
        "prior_net_deposits_usd": 50_000.0,
        "ending_equity_usd": 50_000.0,
        "settled_cash_usd": 1_000.0,
        "monthly_total_returns": _returns(),
        "spy_daily_closes": _spy_closes(),
        "prior_regime_risk_on": True,
        "prices_usd": _prices(),
        "current_shares": {},
        "quotes": _quotes(),
    }
    placed_counts: list[int] = []
    errors: list[BaseException] = []

    def _run() -> None:
        try:
            placed_counts.append(runner.run_cycle(**cycle_params).orders_placed)  # type: ignore[arg-type]
        except BaseException as exc:  # pragma: no cover - defensive
            errors.append(exc)

    t1 = threading.Thread(target=_run)
    t2 = threading.Thread(target=_run)
    t1.start()
    assert started_first.wait(timeout=2.0)
    t2.start()
    release_first.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert not errors
    assert len(placed_counts) == 2
    total_reserved_cash = sum(r.reserved_cash_usd for r in runner._buy_reservations)
    assert total_reserved_cash <= 1_000.0 + 1e-9
    placed_counts.sort()
    assert placed_counts[0] == 0
    assert placed_counts[1] > 0


def test_execute_allows_v7_filtered_sell_reductions(
    frozen_spec_path: Path,
) -> None:
    wide_quotes = dict(_quotes())
    wide_quotes["QQQ"] = V2QuoteSnapshot("QQQ", 500.0, 505.0)
    snapshot = PaperPositionSnapshot(observed_at=NOW, positions={"SPY": 75.0})
    result, delegate = _execute(
        frozen_spec_path,
        config=_active_config(),
        current_shares={"SPY": 75},
        quotes=wide_quotes,
        paper_positions=snapshot,
    )
    assert result.plan.v7_spread_collar_tripped is True
    assert result.plan.ok is False
    assert result.plan.can_submit_orders is True
    assert result.orders_placed == 1
    assert len(delegate.submitted) == 1
    assert delegate.submitted[0].side == "sell"
    assert delegate.submitted[0].symbol == "SPY"
    assert all(order.side == "sell" for order in delegate.submitted)


def test_market_buy_budget_uses_ask_and_spread_allowance(
    frozen_spec_path: Path,
) -> None:
    prices = dict(_prices())
    prices["SCHD"] = 28.00
    quotes = dict(_quotes())
    quotes["SCHD"] = V2QuoteSnapshot("SCHD", 27.99, 28.02)
    plan = _plan(
        frozen_spec_path,
        config=_config(),
        ending_equity_usd=50_000.0,
        settled_cash_usd=28.28,
        prices_usd=prices,
        current_shares={},
        quotes=quotes,
        order_type="market",
    )
    assert plan.ok is True
    assert plan.proposals["SCHD"].delta_shares == 0
    total_ask_cost = sum(
        intent.quantity * quotes[intent.symbol].ask_usd
        + estimate_ibkr_commission_usd(
            int(intent.quantity),
            quotes[intent.symbol].ask_usd,
            pricing_plan="PRO_TIERED",
        )
        for intent in plan.order_intents
        if intent.side == "buy"
    )
    assert total_ask_cost <= 28.28 + 1e-9


def test_execution_runner_dry_run_never_requires_delegate(
    frozen_spec_path: Path,
) -> None:
    runner = V2PaperExecutionRunner(
        config=_config(),
        spec_path=frozen_spec_path,
    )
    assert runner.guarded_port is None
    result = runner.run_cycle(
        prior_hwm_state=_hwm(),
        prior_scaling_state=None,
        prior_net_deposits_usd=50_000.0,
        ending_equity_usd=50_000.0,
        settled_cash_usd=50_000.0,
        monthly_total_returns=_returns(),
        spy_daily_closes=_spy_closes(),
        prior_regime_risk_on=True,
        prices_usd=_prices(),
        current_shares={},
        quotes=_quotes(),
    )
    assert result.plan.order_intents
    assert result.orders_placed == 0
    assert result.ok is True


def test_active_draft_spec_executes_zero_orders(
    draft_spec_path: Path,
) -> None:
    result, delegate = _execute(
        draft_spec_path,
        config=_active_config(),
        current_shares={},
        spec_path=draft_spec_path,
    )
    assert result.plan.ok is False
    assert "V2_SPEC_NOT_FROZEN" in result.plan.fail_closed_reasons
    assert result.orders_placed == 0
    assert delegate.submitted == []


def test_active_missing_loaders_fail_closed(frozen_spec_path: Path) -> None:
    config = _active_config()
    result = execute_v2_paper_cycle(
        config=config,
        prior_hwm_state=_hwm(),
        prior_scaling_state=None,
        prior_net_deposits_usd=50_000.0,
        ending_equity_usd=50_000.0,
        settled_cash_usd=50_000.0,
        monthly_total_returns=_returns(),
        spy_daily_closes=_spy_closes(),
        prior_regime_risk_on=True,
        prices_usd=_prices(),
        current_shares={},
        quotes=_quotes(),
        spec_path=frozen_spec_path,
        delegate=_Delegate(),
    )
    assert result.ok is False
    assert result.orders_placed == 0
    assert "MISSING_HALT_MARKER_LOADER" in result.session_rejected_reasons
    assert "MISSING_HEARTBEAT_LOADER" in result.session_rejected_reasons


# ---------------------------------------------------------------------------
# Repository hygiene
# ---------------------------------------------------------------------------


def test_service_does_not_import_entrypoints_or_http_routes() -> None:
    source = (
        Path(__file__).resolve().parents[1]
        / "src/interactive_brokers_platform/application/v2_paper_service.py"
    ).read_text(encoding="utf-8")
    assert "interactive_brokers_platform.entrypoints" not in source
    assert "interactive_brokers_platform.http_routes" not in source


def test_cloud_uri_literals_are_sanitized() -> None:
    root = Path(__file__).resolve().parents[1]
    files = (
        root / "src/interactive_brokers_platform/application/v2_paper_service.py",
        root / "tests/test_v2_paper_service.py",
    )
    token_pattern = re.compile(re.escape(_GS_NEEDLE) + r"[^\s\"'`)]+")
    allowed_bucket = re.compile(
        r"^" + re.escape(_GS_NEEDLE) + r"example-[a-z0-9._-]+$"
    )
    allowed_placeholder = re.compile(
        r"^" + re.escape(_GS_NEEDLE) + r"<[^>]+>$"
    )
    for path in files:
        source = path.read_text(encoding="utf-8")
        for match in token_pattern.finditer(source):
            token = match.group(0)
            assert allowed_bucket.fullmatch(token) or allowed_placeholder.fullmatch(
                token
            ), (path.name, token)
