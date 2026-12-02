"""Offline tests for the isolated V2 PAPER / PILOT_LIVE pre-submit guard."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path

import pytest

from interactive_brokers_platform.application.v2_pre_submit_guard import (
    PaperPositionSnapshot,
    PilotLiveGuardWiring,
    V2PreSubmitBlocked,
    V2PreSubmitGuardConfig,
    V2PreSubmitGuardedExecutionPort,
    build_pilot_cap_state_store,
    build_v2_guarded_execution_port,
    validate_v2_pre_submit_guard_config,
)
from quant_platform_kit.common.models import ExecutionReport, OrderIntent
from quant_platform_kit.common.pilot_cap_guarded_execution_port import (
    InMemoryPilotCapStateStore,
    PilotAccountFacts,
    PilotCapRejected,
)
from quant_platform_kit.common.pilot_cap_state_store import FilePilotCapStateStore
from quant_platform_kit.execution import SessionGuardRejected
from quant_platform_kit.risk.broker_heartbeat import HEARTBEAT_SCHEMA
from quant_platform_kit.risk.capital_scaling import (
    BLOCK_LENGTHS,
    CapitalScalingConfig,
    CapitalScalingDecision,
    CapitalScalingState,
    RiskAction,
    RiskCurve,
    advance_capital_scaling,
)
from quant_platform_kit.risk.central_halt import HALT_SCHEMA, build_halt_marker
from quant_platform_kit.risk.pilot_live_cap import (
    PilotCapBinding,
    pilot_cap_record_digest,
)

NOW = datetime(2026, 12, 8, 15, 0, tzinfo=timezone.utc)
OUTSIDE_SESSION = datetime(2026, 12, 8, 23, 0, tzinfo=timezone.utc)
PILOT_ACCOUNT = "U1234567"
PILOT_STATE_URI = "gs://example-v2-pilot/state.json"

_UNSET = object()
_RAISE = object()


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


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


def _scaling_config(dd_budget: float = 0.30) -> CapitalScalingConfig:
    return CapitalScalingConfig(dd_budget=dd_budget, nav_ref=100_000.0, k=0.0, f_min=0.5)


def _curve(value: float = 0.05) -> RiskCurve:
    return RiskCurve({block: tuple([value] * 20) for block in BLOCK_LENGTHS})


def _scaling_state() -> CapitalScalingState:
    return CapitalScalingState(
        peak_index=1.0,
        dd_lock=0.30,
        dd_act=0.30,
        lambda_index=20,
        hold=False,
    )


def _decision_at_drawdown(
    drawdown: float,
    *,
    curve_value: float = 0.05,
    rebalance: bool = False,
    owner_confirmed: bool = False,
) -> CapitalScalingDecision:
    return advance_capital_scaling(
        _scaling_state(),
        config=_scaling_config(),
        curve=_curve(curve_value),
        nav_s=100_000.0,
        twr_index=1.0 - drawdown,
        rebalance=rebalance,
        owner_confirmed=owner_confirmed,
    )


def _normal_decision() -> CapitalScalingDecision:
    return _decision_at_drawdown(0.0)


def _yellow_decision() -> CapitalScalingDecision:
    return _decision_at_drawdown(0.10)


def _pause_decision() -> CapitalScalingDecision:
    return _decision_at_drawdown(0.20)


def _no_new_risk_decision() -> CapitalScalingDecision:
    return _decision_at_drawdown(0.30)


def _infeasible_decision() -> CapitalScalingDecision:
    return _decision_at_drawdown(0.0, curve_value=0.50)


def _paper_config(**overrides: object) -> V2PreSubmitGuardConfig:
    base: dict[str, object] = {
        "mode": "paper",
        "service_name": "ibkr-v2-paper-guard",
        "account_id": "DU0000001",
        "paper_enabled": True,
    }
    base.update(overrides)
    return V2PreSubmitGuardConfig(**base)  # type: ignore[arg-type]


def _pilot_config(**overrides: object) -> V2PreSubmitGuardConfig:
    base: dict[str, object] = {
        "mode": "pilot_live",
        "service_name": "ibkr-v2-pilot-live",
        "account_id": PILOT_ACCOUNT,
        "pilot_live_enabled": True,
    }
    base.update(overrides)
    return V2PreSubmitGuardConfig(**base)  # type: ignore[arg-type]


def _order(
    side: str = "buy",
    *,
    symbol: str = "QQQ",
    quantity: float | Decimal = 10.0,
    order_type: str = "limit",
    limit_price: float | None = 100.0,
    account_id: str | None = None,
    metadata: dict[str, object] | None = None,
) -> OrderIntent:
    return OrderIntent(
        symbol=symbol,
        side=side,
        quantity=quantity,
        order_type=order_type,
        limit_price=limit_price,
        account_id=account_id,
        metadata=dict(metadata or {}),
    )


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
        self.cancelled: list[str] = []

    def submit_order(self, order: OrderIntent) -> ExecutionReport:
        self.submitted.append(order)
        return ExecutionReport(
            symbol=order.symbol,
            side=order.side,
            quantity=order.quantity,
            status="submitted",
            broker_order_id=f"ord-{len(self.submitted)}",
        )

    def cancel_order(self, order_id: str) -> dict[str, str]:
        self.cancelled.append(order_id)
        return {"order_id": order_id}


def _guard(
    delegate: _Delegate,
    config: V2PreSubmitGuardConfig,
    *,
    marker: object = _UNSET,
    observations: object = _UNSET,
    decision: object = _UNSET,
    pilot_wiring: PilotLiveGuardWiring | None = None,
    paper_positions: object = _UNSET,
    now: datetime = NOW,
) -> V2PreSubmitGuardedExecutionPort:
    halt_value = _clear_marker(now) if marker is _UNSET else marker
    observation_value = _healthy_observations(now) if observations is _UNSET else observations
    decision_value = _normal_decision() if decision is _UNSET else decision
    positions_loader = None
    if paper_positions is _UNSET:
        if config.mode == "paper":
            positions_loader = _loader(
                PaperPositionSnapshot(
                    observed_at=now,
                    positions={"QQQ": 100.0, "SHY": 100.0},
                )
            )
    elif paper_positions is not None:
        positions_loader = _loader(paper_positions)
    return V2PreSubmitGuardedExecutionPort(
        delegate,
        config=config,
        load_halt_marker=_loader(halt_value),
        load_heartbeat_observations=_loader(observation_value),
        load_capital_scaling_decision=_loader(decision_value),
        pilot_wiring=pilot_wiring,
        load_paper_positions=positions_loader,
        now=_Clock(now),
    )


def _binding(account_id: str = PILOT_ACCOUNT) -> PilotCapBinding:
    return PilotCapBinding(
        strategy_id="v2-pilot-strategy",
        spec_digest="spec-v2",
        broker="ibkr",
        account_key=account_id,
    )


def _record_json(
    binding: PilotCapBinding,
    *,
    max_capital: str = "10000.00",
    max_loss: str = "1000.00",
    step: int = 1,
    signed_at: datetime = NOW - timedelta(days=1),
    valid_until: datetime = NOW + timedelta(days=30),
) -> str:
    return json.dumps(
        {
            "schema_version": "pilot-live-cap.v1",
            "strategy_id": binding.strategy_id,
            "spec_digest": binding.spec_digest,
            "broker": binding.broker,
            "account_key": binding.account_key,
            "signed_by": "owner",
            "signed_at": _iso(signed_at),
            "valid_until": _iso(valid_until),
            "current_step": step,
            "steps": [
                {"step": step, "max_capital": max_capital, "max_loss": max_loss},
            ],
        },
        sort_keys=True,
    )


def _facts(
    *,
    deployed: float = 0.0,
    realized: float = 0.0,
    unrealized: float = 0.0,
    sellable: dict[str, float] | None = None,
    observed_at: datetime = NOW,
) -> PilotAccountFacts:
    return PilotAccountFacts(
        observed_at=observed_at,
        deployed_capital=deployed,
        realized_pnl=realized,
        unrealized_pnl=unrealized,
        sellable=dict(sellable or {}),
    )


def _wiring(
    store: object,
    binding: PilotCapBinding,
    record_json: str,
    facts: PilotAccountFacts,
    *,
    max_facts_age: timedelta = timedelta(minutes=5),
    reservation_hold: timedelta = timedelta(minutes=5),
) -> PilotLiveGuardWiring:
    return PilotLiveGuardWiring(
        binding=binding,
        delegate_account_id=binding.account_key,
        trusted_record_digest=pilot_cap_record_digest(record_json),
        load_record=_loader(record_json),
        load_facts=_loader(facts),
        state_store=store,  # type: ignore[arg-type]
        max_facts_age=max_facts_age,
        reservation_hold=reservation_hold,
    )


# ---------------------------------------------------------------------------
# Configuration matrix
# ---------------------------------------------------------------------------


def test_valid_paper_and_pilot_configs() -> None:
    assert validate_v2_pre_submit_guard_config(_paper_config()) == ()
    assert validate_v2_pre_submit_guard_config(_pilot_config()) == ()


def test_mutable_defensive_symbols_are_rejected() -> None:
    config = _paper_config(defensive_symbols={"SHY"})
    assert "INVALID_DEFENSIVE_SYMBOLS" in validate_v2_pre_submit_guard_config(config)
    with pytest.raises(ValueError):
        _guard(_Delegate(), config)


@pytest.mark.parametrize(
    ("config", "expected_code"),
    [
        (_paper_config(mode="live"), "INVALID_MODE"),
        (_paper_config(account_id="U0000001"), "PAPER_ACCOUNT_MUST_BE_DU_SIMULATED"),
        (_pilot_config(account_id="DU0000001"), "DU_ACCOUNT_NOT_ALLOWED_IN_PILOT_LIVE"),
        (_paper_config(live_enabled=True), "LIVE_MUST_REMAIN_OFF"),
        (_paper_config(kelly_enabled=True), "KELLY_MUST_REMAIN_OFF"),
        (
            _paper_config(stop_loss_return_enabled=True),
            "STOP_LOSS_RETURN_MUST_REMAIN_OFF",
        ),
        (_paper_config(external_reserve_h_usd=1.0), "EXTERNAL_RESERVE_H_MUST_BE_ZERO"),
        (_paper_config(margin_enabled=True), "MARGIN_MUST_BE_DISABLED"),
        (_paper_config(options_enabled=True), "OPTIONS_MUST_BE_DISABLED"),
        (_paper_config(futures_enabled=True), "FUTURES_MUST_BE_DISABLED"),
        (
            _paper_config(pilot_live_enabled=True),
            "PILOT_LIVE_SWITCH_MUST_BE_OFF_IN_PAPER",
        ),
        (_pilot_config(paper_enabled=True), "PAPER_SWITCH_MUST_BE_OFF_IN_PILOT_LIVE"),
        (_pilot_config(service_name="tqqq-pilot-live"), "LEGACY_LIVE_PROFILE_FORBIDDEN"),
        (
            _pilot_config(service_name="soxl-soxx-pilot-live"),
            "LEGACY_LIVE_PROFILE_FORBIDDEN",
        ),
        (
            _pilot_config(service_name="soxl_soxx_trend_income"),
            "LEGACY_LIVE_PROFILE_FORBIDDEN",
        ),
        (
            _pilot_config(service_name="global-etf-rotation-pilot"),
            "LEGACY_LIVE_PROFILE_FORBIDDEN",
        ),
        (
            _pilot_config(service_name="russell-top50-pilot"),
            "LEGACY_LIVE_PROFILE_FORBIDDEN",
        ),
        (
            _pilot_config(service_name="live-demo01-pilot"),
            "LEGACY_LIVE_PROFILE_FORBIDDEN",
        ),
        (
            _paper_config(required_heartbeat_sources=()),
            "INVALID_REQUIRED_HEARTBEAT_SOURCES",
        ),
        (
            _paper_config(required_heartbeat_sources=("ibkr_gateway", "ibkr_gateway")),
            "INVALID_REQUIRED_HEARTBEAT_SOURCES",
        ),
        (
            _paper_config(required_heartbeat_sources=(" ibkr_gateway",)),
            "INVALID_REQUIRED_HEARTBEAT_SOURCES",
        ),
        (_paper_config(halt_max_age=timedelta(0)), "INVALID_HALT_MAX_AGE"),
        (_paper_config(halt_clock_skew=timedelta(seconds=-1)), "INVALID_HALT_CLOCK_SKEW"),
        (_paper_config(heartbeat_max_age=timedelta(0)), "INVALID_HEARTBEAT_MAX_AGE"),
        (
            _paper_config(heartbeat_max_latency_ms=0.0),
            "INVALID_HEARTBEAT_MAX_LATENCY_MS",
        ),
        (_paper_config(allow_degraded_heartbeat=1), "INVALID_ALLOW_DEGRADED_HEARTBEAT_FLAG"),
        (
            _paper_config(defensive_symbols=frozenset({"shy"})),
            "INVALID_DEFENSIVE_SYMBOLS",
        ),
        (
            _paper_config(defensive_symbols=frozenset({" SHY"})),
            "INVALID_DEFENSIVE_SYMBOLS",
        ),
        (
            _paper_config(defensive_symbols={"SHY"}),
            "INVALID_DEFENSIVE_SYMBOLS",
        ),
    ],
)
def test_invalid_config_matrix(
    config: V2PreSubmitGuardConfig,
    expected_code: str,
) -> None:
    assert expected_code in validate_v2_pre_submit_guard_config(config)
    with pytest.raises(ValueError):
        V2PreSubmitGuardedExecutionPort(
            _Delegate(),
            config=config,
            load_halt_marker=_loader(_clear_marker()),
            load_heartbeat_observations=_loader(_healthy_observations()),
            load_capital_scaling_decision=_loader(_normal_decision()),
            now=_Clock(NOW),
        )


def test_pilot_wiring_required_in_pilot_mode() -> None:
    with pytest.raises(ValueError, match="PILOT_WIRING_REQUIRED"):
        _guard(_Delegate(), _pilot_config())


def test_pilot_wiring_forbidden_in_paper_mode(tmp_path: Path) -> None:
    binding = _binding()
    record = _record_json(binding)
    store = build_pilot_cap_state_store(tmp_path / "state.json")
    wiring = _wiring(store, binding, record, _facts())
    with pytest.raises(ValueError, match="PILOT_WIRING_NOT_ALLOWED_IN_PAPER"):
        _guard(_Delegate(), _paper_config(), pilot_wiring=wiring)


def test_in_memory_pilot_state_store_rejected(tmp_path: Path) -> None:
    binding = _binding()
    record = _record_json(binding)
    wiring = _wiring(InMemoryPilotCapStateStore(), binding, record, _facts())
    with pytest.raises(ValueError, match="PILOT_STATE_STORE_MUST_BE_DURABLE"):
        _guard(_Delegate(), _pilot_config(), pilot_wiring=wiring)


def test_pilot_wiring_rejects_non_ibkr_binding(tmp_path: Path) -> None:
    binding = PilotCapBinding(
        strategy_id="v2-pilot-strategy",
        spec_digest="spec-v2",
        broker="schwab",
        account_key=PILOT_ACCOUNT,
    )
    record = _record_json(binding)
    store = build_pilot_cap_state_store(tmp_path / "state.json")
    wiring = _wiring(store, binding, record, _facts())
    with pytest.raises(ValueError, match="PILOT_BINDING_BROKER_MUST_BE_IBKR"):
        _guard(_Delegate(), _pilot_config(), pilot_wiring=wiring)


def test_pilot_wiring_rejects_delegate_account_mismatch(tmp_path: Path) -> None:
    binding = _binding()
    record = _record_json(binding)
    store = build_pilot_cap_state_store(tmp_path / "state.json")
    wiring = _wiring(store, binding, record, _facts())
    object.__setattr__(wiring, "delegate_account_id", "U9999999")
    with pytest.raises(ValueError, match="PILOT_DELEGATE_ACCOUNT_MUST_MATCH_CONFIG"):
        _guard(_Delegate(), _pilot_config(), pilot_wiring=wiring)


# ---------------------------------------------------------------------------
# Switches default to off
# ---------------------------------------------------------------------------


def test_paper_switch_off_constructs_and_blocks() -> None:
    delegate = _Delegate()
    guard = _guard(delegate, _paper_config(paper_enabled=False))
    with pytest.raises(V2PreSubmitBlocked) as blocked:
        guard.submit_order(_order())
    assert blocked.value.reason_codes == ("PAPER_SWITCH_OFF",)
    assert guard.last_decision is blocked.value.decision
    assert guard.last_decision.allowed is False
    assert delegate.submitted == []


def test_pilot_switch_off_constructs_and_blocks(tmp_path: Path) -> None:
    binding = _binding()
    record = _record_json(binding)
    store = build_pilot_cap_state_store(tmp_path / "state.json")
    wiring = _wiring(store, binding, record, _facts())
    delegate = _Delegate()
    guard = _guard(
        delegate,
        _pilot_config(pilot_live_enabled=False),
        pilot_wiring=wiring,
    )
    with pytest.raises(V2PreSubmitBlocked) as blocked:
        guard.submit_order(_order())
    assert blocked.value.reason_codes == ("PILOT_LIVE_SWITCH_OFF",)
    assert delegate.submitted == []


def test_paper_account_mismatch_is_blocked() -> None:
    delegate = _Delegate()
    guard = _guard(delegate, _paper_config())
    with pytest.raises(V2PreSubmitBlocked) as blocked:
        guard.submit_order(_order(account_id="U0000001"))
    assert blocked.value.reason_codes == ("ORDER_ACCOUNT_MISMATCH",)
    assert delegate.submitted == []


def test_paper_missing_account_is_bound_to_config() -> None:
    delegate = _Delegate()
    guard = _guard(delegate, _paper_config(account_id="DU0000002"))
    guard.submit_order(_order(account_id=None))
    assert len(delegate.submitted) == 1
    assert delegate.submitted[0].account_id == "DU0000002"


def test_pilot_account_mismatch_is_blocked_and_missing_account_is_bound(
    tmp_path: Path,
) -> None:
    binding = _binding()
    record = _record_json(binding)
    store = build_pilot_cap_state_store(tmp_path / "state.json")
    wiring = _wiring(store, binding, record, _facts())

    mismatch_delegate = _Delegate()
    mismatch_guard = _guard(
        mismatch_delegate,
        _pilot_config(),
        pilot_wiring=wiring,
    )
    with pytest.raises(V2PreSubmitBlocked) as blocked:
        mismatch_guard.submit_order(_order(account_id="U9999999"))
    assert blocked.value.reason_codes == ("ORDER_ACCOUNT_MISMATCH",)
    assert mismatch_delegate.submitted == []

    missing_delegate = _Delegate()
    missing_guard = _guard(
        missing_delegate,
        _pilot_config(),
        pilot_wiring=wiring,
    )
    missing_guard.submit_order(_order(account_id=None))
    assert len(missing_delegate.submitted) == 1
    assert missing_delegate.submitted[0].account_id == PILOT_ACCOUNT


# ---------------------------------------------------------------------------
# Central halt
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_central_halt_fails_closed(side: str) -> None:
    cases: list[tuple[object, str]] = [
        (None, "CENTRAL_HALT:MISSING_MARKER"),
        ("{not json", "CENTRAL_HALT:INVALID_MARKER"),
        (
            build_halt_marker(
                halted=False,
                reason="CLEAR",
                updated_at=NOW - timedelta(hours=27),
            ),
            "CENTRAL_HALT:STALE_MARKER",
        ),
        (
            build_halt_marker(
                halted=False,
                reason="CLEAR",
                updated_at=NOW - timedelta(minutes=1),
                expires_at=NOW - timedelta(seconds=1),
            ),
            "CENTRAL_HALT:EXPIRED_MARKER",
        ),
        (
            build_halt_marker(
                halted=True,
                reason="OWNER_HALT",
                updated_at=NOW - timedelta(hours=27),
            ),
            "CENTRAL_HALT:OWNER_HALT",
        ),
        (_RAISE, "CENTRAL_HALT_LOAD_FAILED"),
    ]
    for marker, expected in cases:
        delegate = _Delegate()
        guard = _guard(delegate, _paper_config(), marker=marker)
        with pytest.raises(V2PreSubmitBlocked) as blocked:
            guard.submit_order(_order(side))
        assert blocked.value.reason_codes == (expected,)
        assert delegate.submitted == []


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_central_halt_clear_passes(side: str) -> None:
    delegate = _Delegate()
    guard = _guard(delegate, _paper_config())
    guard.submit_order(_order(side))
    assert len(delegate.submitted) == 1
    assert guard.last_decision is not None
    assert guard.last_decision.allowed is True
    assert guard.last_decision.halt is not None
    assert guard.last_decision.halt.halted is False


# ---------------------------------------------------------------------------
# Broker heartbeat
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_broker_heartbeat_fails_closed(side: str) -> None:
    malformed = list(_healthy_observations())
    malformed.append("{not json")
    cases: list[tuple[object, str]] = [
        (
            _healthy_observations()[:2],
            "BROKER_HEARTBEAT:MISSING_SOURCE:vps_probe",
        ),
        (
            [
                _observation("ibkr_gateway", now=NOW - timedelta(minutes=3)),
                _observation("market_data"),
                _observation("vps_probe"),
            ],
            "BROKER_HEARTBEAT:STALE_SOURCE:ibkr_gateway",
        ),
        (
            [
                _observation("ibkr_gateway", latency_ms=6000.0),
                _observation("market_data"),
                _observation("vps_probe"),
            ],
            "BROKER_HEARTBEAT:SLOW_SOURCE:ibkr_gateway",
        ),
        (
            [
                _observation("ibkr_gateway", status="failed"),
                _observation("market_data"),
                _observation("vps_probe"),
            ],
            "BROKER_HEARTBEAT:FAILED_SOURCE:ibkr_gateway",
        ),
        (
            [
                _observation("ibkr_gateway", status="degraded"),
                _observation("market_data"),
                _observation("vps_probe"),
            ],
            "BROKER_HEARTBEAT:DEGRADED_SOURCE:ibkr_gateway",
        ),
        (malformed, "BROKER_HEARTBEAT:INVALID_OBSERVATION"),
        (_RAISE, "BROKER_HEARTBEAT_LOAD_FAILED"),
        ("not-a-sequence", "BROKER_HEARTBEAT_LOAD_FAILED"),
        (b"not-a-sequence", "BROKER_HEARTBEAT_LOAD_FAILED"),
    ]
    for observations, expected in cases:
        delegate = _Delegate()
        guard = _guard(delegate, _paper_config(), observations=observations)
        with pytest.raises(V2PreSubmitBlocked) as blocked:
            guard.submit_order(_order(side))
        assert expected in blocked.value.reason_codes
        assert delegate.submitted == []


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_healthy_heartbeat_passes(side: str) -> None:
    delegate = _Delegate()
    guard = _guard(delegate, _paper_config())
    guard.submit_order(_order(side))
    assert len(delegate.submitted) == 1
    assert guard.last_decision is not None
    assert guard.last_decision.heartbeat is not None
    assert guard.last_decision.heartbeat.healthy is True


# ---------------------------------------------------------------------------
# OD-12 drawdown action table
# ---------------------------------------------------------------------------


def test_od12_normal_buy_and_sell_pass() -> None:
    for side in ("buy", "sell"):
        delegate = _Delegate()
        guard = _guard(delegate, _paper_config(), decision=_normal_decision())
        guard.submit_order(_order(side))
        assert len(delegate.submitted) == 1
        assert guard.last_decision is not None
        assert guard.last_decision.capital_scaling_action == "NORMAL"
        assert guard.last_decision.capital_scaling_yellow_alert is False


def test_od12_yellow_buy_and_sell_pass_with_alert() -> None:
    decision = _yellow_decision()
    assert decision.action is RiskAction.YELLOW
    for side in ("buy", "sell"):
        delegate = _Delegate()
        guard = _guard(delegate, _paper_config(), decision=decision)
        guard.submit_order(_order(side))
        assert len(delegate.submitted) == 1
        assert guard.last_decision is not None
        assert guard.last_decision.capital_scaling_action == "YELLOW"
        assert guard.last_decision.capital_scaling_yellow_alert is True


def test_od12_pause_blocks_risk_buy_allows_defensive_buy_and_sell() -> None:
    decision = _pause_decision()
    assert decision.action is RiskAction.PAUSE_NEW_MONEY

    risk_delegate = _Delegate()
    risk_guard = _guard(risk_delegate, _paper_config(), decision=decision)
    with pytest.raises(V2PreSubmitBlocked) as blocked:
        risk_guard.submit_order(_order(symbol="QQQ"))
    assert blocked.value.reason_codes == ("OD12_PAUSE_NEW_MONEY",)
    assert risk_delegate.submitted == []

    defensive_delegate = _Delegate()
    defensive_guard = _guard(defensive_delegate, _paper_config(), decision=decision)
    defensive_guard.submit_order(_order(symbol="SHY"))
    assert len(defensive_delegate.submitted) == 1

    sell_delegate = _Delegate()
    sell_guard = _guard(sell_delegate, _paper_config(), decision=decision)
    sell_guard.submit_order(_order("sell", symbol="QQQ"))
    assert len(sell_delegate.submitted) == 1


def test_od12_no_new_risk_blocks_all_buys_and_allows_sell() -> None:
    decision = _no_new_risk_decision()
    assert decision.action is RiskAction.NO_NEW_RISK
    assert decision.state.hold is True
    assert decision.lambda_eff is None

    for symbol in ("QQQ", "SHY"):
        delegate = _Delegate()
        guard = _guard(delegate, _paper_config(), decision=decision)
        with pytest.raises(V2PreSubmitBlocked) as blocked:
            guard.submit_order(_order(symbol=symbol))
        assert blocked.value.reason_codes == ("OD12_NO_NEW_RISK",)
        assert delegate.submitted == []

    sell_delegate = _Delegate()
    sell_guard = _guard(sell_delegate, _paper_config(), decision=decision)
    sell_guard.submit_order(_order("sell", symbol="QQQ"))
    assert len(sell_delegate.submitted) == 1


def test_od12_no_new_risk_stays_sticky_after_recovery() -> None:
    breached = _no_new_risk_decision()
    recovered = advance_capital_scaling(
        breached.state,
        config=_scaling_config(),
        curve=_curve(),
        nav_s=100_000.0,
        twr_index=1.0,
        rebalance=False,
        owner_confirmed=False,
    )
    assert recovered.action is RiskAction.NO_NEW_RISK
    assert recovered.state.hold is True

    delegate = _Delegate()
    guard = _guard(delegate, _paper_config(), decision=recovered)
    with pytest.raises(V2PreSubmitBlocked) as blocked:
        guard.submit_order(_order(symbol="SHY"))
    assert blocked.value.reason_codes == ("OD12_NO_NEW_RISK",)
    assert delegate.submitted == []


def test_od12_infeasible_curve_blocks_buy() -> None:
    decision = _infeasible_decision()
    assert decision.lambda_eff is None

    delegate = _Delegate()
    guard = _guard(delegate, _paper_config(), decision=decision)
    with pytest.raises(V2PreSubmitBlocked) as blocked:
        guard.submit_order(_order())
    assert blocked.value.reason_codes == ("OD12_NO_NEW_RISK",)
    assert delegate.submitted == []


@pytest.mark.parametrize("decision", [_RAISE, None])
def test_od12_unavailable_blocks_buy_but_allows_sell(decision: object) -> None:
    buy_delegate = _Delegate()
    buy_guard = _guard(buy_delegate, _paper_config(), decision=decision)
    with pytest.raises(V2PreSubmitBlocked) as blocked:
        buy_guard.submit_order(_order())
    assert blocked.value.reason_codes == ("OD12_DECISION_UNAVAILABLE",)
    assert buy_delegate.submitted == []

    sell_delegate = _Delegate()
    sell_guard = _guard(sell_delegate, _paper_config(), decision=decision)
    sell_guard.submit_order(_order("sell"))
    assert len(sell_delegate.submitted) == 1
    assert sell_guard.last_decision is not None
    assert sell_guard.last_decision.capital_scaling_action == "UNAVAILABLE"


@pytest.mark.parametrize("decision_factory", [_normal_decision, _pause_decision])
def test_option_or_derivative_order_is_blocked_before_od12(decision_factory) -> None:
    extra_order = _order(symbol="SHY")
    object.__setattr__(
        extra_order,
        "extra",
        {"right": "C", "strike": 82.0, "expiration": "20261218"},
    )
    orders = [
        _order(
            symbol="SHY",
            metadata={"right": "C", "strike": 82.0, "expiration": "20261218"},
        ),
        _order(symbol="SHY", metadata={"asset_class": "option"}),
        _order(symbol="SHY", metadata={"sec_type": "OPT"}),
        extra_order,
    ]
    for order in orders:
        delegate = _Delegate()
        guard = _guard(delegate, _paper_config(), decision=decision_factory())
        with pytest.raises(V2PreSubmitBlocked) as blocked:
            guard.submit_order(order)
        assert blocked.value.reason_codes == ("INSTRUMENT_UNSUPPORTED",)
        assert delegate.submitted == []


# ---------------------------------------------------------------------------
# Order and clock validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "order",
    [
        object(),
        _order(symbol="   "),
        _order(side="short"),
        _order(side=" buy"),
        _order(quantity=-1.0),
        _order(quantity=0.5),
        _order(quantity=Decimal("10.5")),
        _order(quantity=float("nan")),
        _order(quantity=float("inf")),
        _order(limit_price=-1.0),
        _order(quantity=0.0, order_type="market", limit_price=None),
    ],
)
def test_invalid_orders_fail_closed(order: object) -> None:
    delegate = _Delegate()
    guard = _guard(delegate, _paper_config())
    with pytest.raises(V2PreSubmitBlocked) as blocked:
        guard.submit_order(order)  # type: ignore[arg-type]
    assert blocked.value.reason_codes == ("ORDER_INVALID",)
    assert delegate.submitted == []


def test_dollar_notional_buy_is_rejected() -> None:
    delegate = _Delegate()
    guard = _guard(delegate, _paper_config())
    order = _order(
        quantity=0.0,
        order_type="market",
        limit_price=None,
        metadata={"notional_usd": 500.0},
    )
    with pytest.raises(V2PreSubmitBlocked) as blocked:
        guard.submit_order(order)
    assert blocked.value.reason_codes == ("ORDER_INVALID",)
    assert delegate.submitted == []


@pytest.mark.parametrize("symbol", [" SHY ", "SHY ", " SHY", "SH Y"])
def test_symbol_with_whitespace_is_rejected(symbol: str) -> None:
    delegate = _Delegate()
    guard = _guard(delegate, _paper_config())
    with pytest.raises(V2PreSubmitBlocked) as blocked:
        guard.submit_order(_order(symbol=symbol))
    assert blocked.value.reason_codes == ("ORDER_INVALID",)
    assert delegate.submitted == []


def test_lowercase_symbol_is_canonicalized_for_checks_and_forwarding() -> None:
    delegate = _Delegate()
    guard = _guard(delegate, _paper_config(), decision=_pause_decision())
    guard.submit_order(_order(symbol="shy"))
    assert len(delegate.submitted) == 1
    assert delegate.submitted[0].symbol == "SHY"


def test_naive_clock_fails_closed() -> None:
    delegate = _Delegate()
    guard = V2PreSubmitGuardedExecutionPort(
        delegate,
        config=_paper_config(),
        load_halt_marker=_loader(_clear_marker()),
        load_heartbeat_observations=_loader(_healthy_observations()),
        load_capital_scaling_decision=_loader(_normal_decision()),
        now=_Clock(datetime(2026, 12, 8, 15, 0)),
    )
    with pytest.raises(V2PreSubmitBlocked) as blocked:
        guard.submit_order(_order())
    assert blocked.value.reason_codes == ("INVALID_CLOCK",)
    assert delegate.submitted == []


def test_case_insensitive_side_is_canonicalized() -> None:
    delegate = _Delegate()
    guard = _guard(delegate, _paper_config())
    guard.submit_order(_order("BUY"))
    assert len(delegate.submitted) == 1
    assert delegate.submitted[0].side == "buy"


def test_decision_as_dict_is_json_serializable() -> None:
    delegate = _Delegate()
    guard = _guard(delegate, _paper_config())
    guard.submit_order(_order())
    assert guard.last_decision is not None
    payload = guard.last_decision.as_dict()
    assert payload["allowed"] is True
    assert payload["mode"] == "paper"
    assert payload["halt"]["halted"] is False
    assert payload["heartbeat"]["healthy"] is True
    assert payload["capital_scaling_action"] == "NORMAL"
    json.dumps(payload)


# ---------------------------------------------------------------------------
# Durable PILOT_LIVE state store
# ---------------------------------------------------------------------------


def test_build_file_pilot_cap_state_store(tmp_path: Path) -> None:
    store = build_pilot_cap_state_store(tmp_path / "state.json")
    assert isinstance(store, FilePilotCapStateStore)


def test_build_gcs_pilot_cap_state_store() -> None:
    def client_factory() -> object:
        return object()

    store = build_pilot_cap_state_store(
        PILOT_STATE_URI,
        project_id="example-project",
        client_factory=client_factory,
    )
    assert store.__class__.__name__ == "GcsPilotCapStateStore"


@pytest.mark.parametrize(
    "location",
    [
        "relative/state.json",
        "http://example.com/state.json",
        "",
        "   ",
        " state.json ",
        123,
        Path("relative/state.json"),
    ],
)
def test_build_pilot_cap_state_store_rejects_invalid_location(location: object) -> None:
    with pytest.raises(ValueError):
        build_pilot_cap_state_store(location)  # type: ignore[arg-type]


def test_pilot_buy_under_cap_persists_reservation(tmp_path: Path) -> None:
    binding = _binding()
    record = _record_json(binding)
    store = build_pilot_cap_state_store(tmp_path / "state.json")
    wiring = _wiring(store, binding, record, _facts())
    delegate = _Delegate()
    guard = _guard(delegate, _pilot_config(), pilot_wiring=wiring)

    guard.submit_order(_order(quantity=10.0, limit_price=100.0))

    assert len(delegate.submitted) == 1
    document, version = store.load()
    assert document is not None
    assert version != 0
    body = json.loads(json.loads(document)["body"])
    pending = body["pending"]
    assert pending
    assert any(
        side == "buy" and symbol == "QQQ" and Decimal(amount) == Decimal("1000")
        for _, _, side, symbol, amount in pending
    )


def test_pilot_buy_exceeding_cap_is_rejected(tmp_path: Path) -> None:
    binding = _binding()
    record = _record_json(binding)
    store = build_pilot_cap_state_store(tmp_path / "state.json")
    wiring = _wiring(store, binding, record, _facts())
    delegate = _Delegate()
    guard = _guard(delegate, _pilot_config(), pilot_wiring=wiring)

    with pytest.raises(PilotCapRejected) as rejected:
        guard.submit_order(_order(quantity=200.0, limit_price=100.0))
    assert "CAPITAL_EXCEEDED" in rejected.value.reasons
    assert delegate.submitted == []


def test_pilot_zero_quantity_dollar_order_does_not_consume_cap(tmp_path: Path) -> None:
    binding = _binding()
    record = _record_json(binding, max_capital="10000.00")
    store = build_pilot_cap_state_store(tmp_path / "state.json")
    wiring = _wiring(store, binding, record, _facts())
    delegate = _Delegate()
    guard = _guard(delegate, _pilot_config(), pilot_wiring=wiring)

    unsupported = _order(
        quantity=0.0,
        order_type="market",
        limit_price=None,
        metadata={"notional_usd": 10000.0},
    )
    with pytest.raises(V2PreSubmitBlocked) as blocked:
        guard.submit_order(unsupported)
    assert blocked.value.reason_codes == ("ORDER_INVALID",)
    assert delegate.submitted == []

    guard.submit_order(_order(quantity=10.0, limit_price=100.0))
    assert len(delegate.submitted) == 1


def test_pilot_max_loss_latch_survives_process_restart(tmp_path: Path) -> None:
    binding = _binding()
    record = _record_json(binding, max_loss="1000.00")
    state_path = tmp_path / "state.json"
    facts = _facts(realized=-1000.0, sellable={"QQQ": 100.0})

    first_store = build_pilot_cap_state_store(state_path)
    first_wiring = _wiring(first_store, binding, record, facts)
    first_delegate = _Delegate()
    first_guard = _guard(
        first_delegate,
        _pilot_config(),
        pilot_wiring=first_wiring,
    )
    with pytest.raises(PilotCapRejected) as first_rejected:
        first_guard.submit_order(_order(quantity=10.0, limit_price=100.0))
    assert "MAX_LOSS_REACHED" in first_rejected.value.reasons
    assert first_delegate.submitted == []

    # A fresh guard over the same path simulates a process restart.  The
    # recovered facts are well inside the loss limit, so only the persisted
    # sticky latch can still refuse the buy.
    recovered_facts = _facts(realized=0.0, unrealized=0.0, sellable={"QQQ": 100.0})
    second_store = build_pilot_cap_state_store(state_path)
    second_wiring = _wiring(second_store, binding, record, recovered_facts)
    second_delegate = _Delegate()
    second_guard = _guard(
        second_delegate,
        _pilot_config(),
        pilot_wiring=second_wiring,
    )
    with pytest.raises(PilotCapRejected) as second_rejected:
        second_guard.submit_order(_order(quantity=10.0, limit_price=100.0))
    assert "MAX_LOSS_REACHED" in second_rejected.value.reasons
    assert second_delegate.submitted == []

    second_guard.submit_order(_order("sell", quantity=10.0, limit_price=100.0))
    assert len(second_delegate.submitted) == 1


class NotFound(Exception):
    pass


class PreconditionFailed(Exception):
    pass


class _FakeGcsBlob:
    def __init__(self, bucket: _FakeGcsBucket, name: str) -> None:
        self._bucket = bucket
        self._name = name
        self.generation = 0

    def reload(self) -> None:
        if self._name not in self._bucket.documents:
            raise NotFound()
        self.generation = self._bucket.generations[self._name]

    def download_as_text(
        self,
        *,
        encoding: str = "utf-8",
        if_generation_match: int | None = None,
    ) -> str:
        if self._name not in self._bucket.documents:
            raise NotFound()
        if (
            if_generation_match is not None
            and if_generation_match != self._bucket.generations[self._name]
        ):
            raise PreconditionFailed()
        return self._bucket.documents[self._name]

    def upload_from_string(
        self,
        document: str,
        *,
        content_type: str | None = None,
        if_generation_match: int | None = None,
    ) -> None:
        current = self._bucket.generations.get(self._name, 0)
        if if_generation_match != current:
            raise PreconditionFailed()
        self._bucket.documents[self._name] = document
        self._bucket.generations[self._name] = current + 1


class _FakeGcsBucket:
    def __init__(self) -> None:
        self.documents: dict[str, str] = {}
        self.generations: dict[str, int] = {}

    def blob(self, name: str) -> _FakeGcsBlob:
        return _FakeGcsBlob(self, name)


class _FakeGcsClient:
    def __init__(self) -> None:
        self.bucket_instance = _FakeGcsBucket()

    def bucket(self, name: str) -> _FakeGcsBucket:
        assert name == "example-v2-pilot"
        return self.bucket_instance


def test_pilot_gcs_cas_integration() -> None:
    client = _FakeGcsClient()

    def client_factory() -> _FakeGcsClient:
        return client

    store = build_pilot_cap_state_store(
        PILOT_STATE_URI,
        client_factory=client_factory,
    )
    binding = _binding()
    record = _record_json(binding)
    wiring = _wiring(store, binding, record, _facts())
    delegate = _Delegate()
    guard = _guard(delegate, _pilot_config(), pilot_wiring=wiring)

    guard.submit_order(_order(quantity=10.0, limit_price=100.0))

    assert len(delegate.submitted) == 1
    assert client.bucket_instance.generations["state.json"] >= 1


# ---------------------------------------------------------------------------
# Composition with the session guard
# ---------------------------------------------------------------------------


def test_composition_blocks_outside_regular_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from quant_platform_kit.common import session_guarded_execution_port as session_guard

    # The repository-wide fixture pins the guard's datetime subclass; restore
    # the real class so this test can inject its own explicit instant.
    monkeypatch.setattr(session_guard, "datetime", datetime)
    delegate = _Delegate()
    guard = build_v2_guarded_execution_port(
        delegate,
        config=_paper_config(),
        load_halt_marker=_loader(_clear_marker(OUTSIDE_SESSION)),
        load_heartbeat_observations=_loader(_healthy_observations(OUTSIDE_SESSION)),
        load_capital_scaling_decision=_loader(_normal_decision()),
        now=_Clock(OUTSIDE_SESSION),
    )
    with pytest.raises(SessionGuardRejected):
        guard.submit_order(_order())
    assert delegate.submitted == []


def test_composition_passes_during_regular_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from quant_platform_kit.common import session_guarded_execution_port as session_guard

    monkeypatch.setattr(session_guard, "datetime", datetime)
    delegate = _Delegate()
    guard = build_v2_guarded_execution_port(
        delegate,
        config=_paper_config(),
        load_halt_marker=_loader(_clear_marker(NOW)),
        load_heartbeat_observations=_loader(_healthy_observations(NOW)),
        load_capital_scaling_decision=_loader(_normal_decision()),
        now=_Clock(NOW),
    )
    guard.submit_order(_order())
    assert len(delegate.submitted) == 1


# ---------------------------------------------------------------------------
# Cancels and isolation
# ---------------------------------------------------------------------------


def test_cancel_order_always_delegates_even_when_submits_block() -> None:
    delegate = _Delegate()
    guard = _guard(
        delegate,
        _paper_config(paper_enabled=False),
        marker=_RAISE,
        observations=_RAISE,
        decision=_RAISE,
    )
    assert guard.cancel_order("order-1") == {"order_id": "order-1"}
    assert delegate.cancelled == ["order-1"]


def test_guard_does_not_import_entrypoints_or_http_routes() -> None:
    source = (
        Path(__file__).resolve().parents[1]
        / "src/interactive_brokers_platform/application/v2_pre_submit_guard.py"
    ).read_text(encoding="utf-8")
    assert "interactive_brokers_platform.entrypoints" not in source
    assert "interactive_brokers_platform.http_routes" not in source


def test_rejects_non_mapping_metadata_and_falsy_strike_and_notional_with_whole_qty() -> None:
    delegate = _Delegate()
    guard = _guard(
        delegate,
        _paper_config(),
        decision=_pause_decision(),
    )

    pair_list_option = OrderIntent(
        symbol="SHY",
        side="buy",
        quantity=1.0,
        metadata=[("right", "C"), ("strike", 82.0), ("expiration", "20261218")],  # type: ignore[arg-type]
    )
    with pytest.raises(V2PreSubmitBlocked) as pair_exc:
        guard.submit_order(pair_list_option)
    assert "INSTRUMENT_UNSUPPORTED" in pair_exc.value.reason_codes

    zero_strike_order = OrderIntent(
        symbol="SHY",
        side="buy",
        quantity=1.0,
        metadata={"strike": 0},
    )
    with pytest.raises(V2PreSubmitBlocked) as strike_exc:
        guard.submit_order(zero_strike_order)
    assert "INSTRUMENT_UNSUPPORTED" in strike_exc.value.reason_codes

    whole_plus_notional = OrderIntent(
        symbol="SHY",
        side="buy",
        quantity=1.0,
        metadata={"notional_usd": 100.0},
    )
    with pytest.raises(V2PreSubmitBlocked) as notional_exc:
        guard.submit_order(whole_plus_notional)
    assert "ORDER_INVALID" in notional_exc.value.reason_codes
    assert delegate.submitted == []


def test_freshness_rechecked_against_clock_after_slow_loaders() -> None:
    # Case 1: heartbeat becomes stale while the heartbeat loader blocks.
    clock = _Clock(NOW)
    observations = _healthy_observations(NOW - timedelta(seconds=90))

    def slow_heartbeat_loader():
        clock.moment = NOW + timedelta(seconds=45)
        return observations

    delegate = _Delegate()
    guard = V2PreSubmitGuardedExecutionPort(
        delegate,
        config=_paper_config(heartbeat_max_age=timedelta(minutes=2)),
        load_halt_marker=_loader(_clear_marker(NOW)),
        load_heartbeat_observations=slow_heartbeat_loader,
        load_capital_scaling_decision=_loader(_normal_decision()),
        now=clock,
    )
    with pytest.raises(V2PreSubmitBlocked) as hb_exc:
        guard.submit_order(_order())
    assert any(code.startswith("BROKER_HEARTBEAT:STALE_SOURCE:") for code in hb_exc.value.reason_codes)
    assert delegate.submitted == []

    # Case 2: halt & heartbeat pass initially, then a slow OD-12 loader causes
    # the heartbeat to expire before delegation.
    clock2 = _Clock(NOW)
    observations2 = _healthy_observations(NOW - timedelta(seconds=90))

    def slow_od12_loader():
        clock2.moment = NOW + timedelta(seconds=45)
        return _normal_decision()

    delegate2 = _Delegate()
    guard2 = V2PreSubmitGuardedExecutionPort(
        delegate2,
        config=_paper_config(heartbeat_max_age=timedelta(minutes=2)),
        load_halt_marker=_loader(_clear_marker(NOW)),
        load_heartbeat_observations=_loader(observations2),
        load_capital_scaling_decision=slow_od12_loader,
        now=clock2,
    )
    with pytest.raises(V2PreSubmitBlocked) as pre_del_exc:
        guard2.submit_order(_order())
    assert any(
        code.startswith("BROKER_HEARTBEAT:STALE_SOURCE:") for code in pre_del_exc.value.reason_codes
    )
    assert delegate2.submitted == []

    # Case 3: slow halt loader pushes clock past halt_max_age.
    clock3 = _Clock(NOW)
    marker3 = _clear_marker(NOW - timedelta(hours=25, minutes=30))

    def slow_halt_loader():
        clock3.moment = NOW + timedelta(minutes=45)
        return marker3

    delegate3 = _Delegate()
    guard3 = V2PreSubmitGuardedExecutionPort(
        delegate3,
        config=_paper_config(),
        load_halt_marker=slow_halt_loader,
        load_heartbeat_observations=_loader(_healthy_observations(NOW + timedelta(minutes=45))),
        load_capital_scaling_decision=_loader(_normal_decision()),
        now=clock3,
    )
    with pytest.raises(V2PreSubmitBlocked) as halt_exc:
        guard3.submit_order(_order())
    assert halt_exc.value.reason_codes == ("CENTRAL_HALT:STALE_MARKER",)
    assert delegate3.submitted == []


@pytest.mark.parametrize("decision_case", [_no_new_risk_decision(), None, _RAISE])
def test_paper_sell_requires_proven_long_and_pending_reduction(decision_case: object) -> None:
    # Missing position loader blocks sell fail-closed.
    delegate = _Delegate()
    guard_no_loader = _guard(
        delegate,
        _paper_config(),
        decision=decision_case,
        paper_positions=None,
    )
    with pytest.raises(V2PreSubmitBlocked) as exc_missing:
        guard_no_loader.submit_order(_order("sell", symbol="QQQ", quantity=10.0))
    assert exc_missing.value.reason_codes == ("PAPER_SELL_REDUCTION_UNPROVEN",)
    assert delegate.submitted == []

    # Overselling beyond (held - pending_sell) is refused (no shorting).
    snap = PaperPositionSnapshot(
        observed_at=NOW,
        positions={"QQQ": 10.0},
        pending_sell_quantities={"QQQ": 4.0},
    )
    guard_with_snap = _guard(
        delegate,
        _paper_config(),
        decision=decision_case,
        paper_positions=snap,
    )
    with pytest.raises(V2PreSubmitBlocked) as exc_over:
        guard_with_snap.submit_order(_order("sell", symbol="QQQ", quantity=7.0))
    assert exc_over.value.reason_codes == ("PAPER_SELL_REDUCTION_UNPROVEN",)

    # Unheld symbol sell is refused.
    with pytest.raises(V2PreSubmitBlocked) as exc_unheld:
        guard_with_snap.submit_order(_order("sell", symbol="SCHD", quantity=1.0))
    assert exc_unheld.value.reason_codes == ("PAPER_SELL_REDUCTION_UNPROVEN",)

    # Stale position snapshot is refused.
    stale_snap = PaperPositionSnapshot(
        observed_at=NOW - timedelta(minutes=5),
        positions={"QQQ": 100.0},
    )
    guard_stale = _guard(
        delegate,
        _paper_config(paper_positions_max_age=timedelta(minutes=2)),
        decision=decision_case,
        paper_positions=stale_snap,
    )
    with pytest.raises(V2PreSubmitBlocked) as exc_stale:
        guard_stale.submit_order(_order("sell", symbol="QQQ", quantity=1.0))
    assert exc_stale.value.reason_codes == ("PAPER_SELL_REDUCTION_UNPROVEN",)
    assert delegate.submitted == []

    # Exact remaining sellable quantity (10 - 4 = 6) passes.
    guard_with_snap.submit_order(_order("sell", symbol="QQQ", quantity=6.0))
    assert len(delegate.submitted) == 1
    assert delegate.submitted[0].quantity == 6.0


def test_paper_sell_reserves_quantity_across_consecutive_submits_against_same_snapshot() -> None:
    clock = _Clock(NOW)
    snapshot = PaperPositionSnapshot(
        observed_at=NOW,
        positions={"QQQ": 10.0},
    )
    delegate = _Delegate()
    guard = V2PreSubmitGuardedExecutionPort(
        delegate,
        config=_paper_config(paper_positions_max_age=timedelta(minutes=2)),
        load_halt_marker=lambda: _clear_marker(clock.moment),
        load_heartbeat_observations=lambda: _healthy_observations(clock.moment),
        load_capital_scaling_decision=_loader(_no_new_risk_decision()),
        load_paper_positions=lambda: snapshot,
        now=clock,
    )

    # First 10-share sell succeeds and reserves all 10 shares.
    guard.submit_order(_order("sell", symbol="QQQ", quantity=10.0))
    assert len(delegate.submitted) == 1

    # Second sell against the same still-fresh snapshot must be refused.
    clock.moment = NOW + timedelta(seconds=10)
    with pytest.raises(V2PreSubmitBlocked) as second_exc:
        guard.submit_order(_order("sell", symbol="QQQ", quantity=10.0))
    assert second_exc.value.reason_codes == ("PAPER_SELL_REDUCTION_UNPROVEN",)
    assert len(delegate.submitted) == 1

    # Even after paper_positions_max_age elapses, a snapshot that does NOT
    # explicitly reconcile ord-1 must NOT drop the reservation.
    later = NOW + timedelta(minutes=3)
    clock.moment = later
    snapshot = PaperPositionSnapshot(observed_at=later, positions={"QQQ": 10.0})
    with pytest.raises(V2PreSubmitBlocked) as unreconciled_exc:
        guard.submit_order(_order("sell", symbol="QQQ", quantity=4.0))
    assert unreconciled_exc.value.reason_codes == ("PAPER_SELL_REDUCTION_UNPROVEN",)
    assert len(delegate.submitted) == 1

    # Once the broker snapshot explicitly reconciles ord-1, remaining shares sell.
    snapshot = PaperPositionSnapshot(
        observed_at=later,
        positions={"QQQ": 4.0},
        reconciled_order_ids=frozenset({"ord-1"}),
    )
    guard.submit_order(_order("sell", symbol="QQQ", quantity=4.0))
    assert len(delegate.submitted) == 2

    # Unknown-outcome submission (delegate raises before returning an order ID)
    # retains its reservation permanently rather than expiring on snapshot age.
    class _TimeoutDelegate(_Delegate):
        def submit_order(self, order: OrderIntent) -> ExecutionReport:
            self.submitted.append(order)
            raise TimeoutError("broker ack timed out")

    clock_u = _Clock(NOW)
    snap_u = PaperPositionSnapshot(observed_at=NOW, positions={"QQQ": 10.0})
    timeout_delegate = _TimeoutDelegate()
    guard_u = V2PreSubmitGuardedExecutionPort(
        timeout_delegate,
        config=_paper_config(paper_positions_max_age=timedelta(minutes=2)),
        load_halt_marker=lambda: _clear_marker(clock_u.moment),
        load_heartbeat_observations=lambda: _healthy_observations(clock_u.moment),
        load_capital_scaling_decision=_loader(_no_new_risk_decision()),
        load_paper_positions=lambda: snap_u,
        now=clock_u,
    )
    with pytest.raises(TimeoutError):
        guard_u.submit_order(_order("sell", symbol="QQQ", quantity=10.0))

    clock_u.moment = NOW + timedelta(minutes=10)
    snap_u = PaperPositionSnapshot(observed_at=clock_u.moment, positions={"QQQ": 10.0})
    with pytest.raises(V2PreSubmitBlocked) as unknown_exc:
        guard_u.submit_order(_order("sell", symbol="QQQ", quantity=10.0))
    assert unknown_exc.value.reason_codes == ("PAPER_SELL_REDUCTION_UNPROVEN",)
    assert len(timeout_delegate.submitted) == 1


def test_paper_sell_releases_reservation_on_definitive_session_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from quant_platform_kit.common import session_guarded_execution_port as session_guard

    monkeypatch.setattr(session_guard, "datetime", datetime)
    clock = _Clock(OUTSIDE_SESSION)
    delegate = _Delegate()
    guard = build_v2_guarded_execution_port(
        delegate,
        config=_paper_config(),
        load_halt_marker=lambda: _clear_marker(clock.moment),
        load_heartbeat_observations=lambda: _healthy_observations(clock.moment),
        load_capital_scaling_decision=_loader(_no_new_risk_decision()),
        load_paper_positions=lambda: PaperPositionSnapshot(
            observed_at=clock.moment,
            positions={"QQQ": 10.0},
        ),
        now=clock,
    )
    # After-hours sell is definitively refused before reaching the broker.
    with pytest.raises(SessionGuardRejected):
        guard.submit_order(_order("sell", symbol="QQQ", quantity=10.0))
    assert delegate.submitted == []

    # Once regular market hours open, all 10 shares remain sellable.
    clock.moment = NOW + timedelta(days=1)
    guard.submit_order(_order("sell", symbol="QQQ", quantity=10.0))
    assert len(delegate.submitted) == 1


def test_paper_sell_releases_reservation_only_on_definitive_rejection_report() -> None:
    class _RejectionDelegate(_Delegate):
        def __init__(self) -> None:
            super().__init__()
            self.responses: list[ExecutionReport] = []

        def submit_order(self, order: OrderIntent) -> ExecutionReport:
            self.submitted.append(order)
            return self.responses.pop(0)

    delegate = _RejectionDelegate()
    delegate.responses = [
        ExecutionReport(
            symbol="QQQ",
            side="sell",
            quantity=10.0,
            status="rejected",
            broker_order_id=None,
        ),
        ExecutionReport(
            symbol="QQQ",
            side="sell",
            quantity=10.0,
            status="rejected",
            filled_quantity=2.0,
            broker_order_id=None,
        ),
    ]
    guard = V2PreSubmitGuardedExecutionPort(
        delegate,
        config=_paper_config(),
        load_halt_marker=_loader(_clear_marker(NOW)),
        load_heartbeat_observations=_loader(_healthy_observations(NOW)),
        load_capital_scaling_decision=_loader(_no_new_risk_decision()),
        load_paper_positions=_loader(
            PaperPositionSnapshot(observed_at=NOW, positions={"QQQ": 10.0})
        ),
        now=_Clock(NOW),
    )

    # Pure rejection with no broker_order_id and zero fills releases reservation.
    first = guard.submit_order(_order("sell", symbol="QQQ", quantity=10.0))
    assert first.status == "rejected"

    # Subsequent sell of all 10 shares is therefore still allowed.
    second = guard.submit_order(_order("sell", symbol="QQQ", quantity=10.0))
    assert second.filled_quantity == 2.0

    # A report with non-zero filled_quantity and no order ID keeps reservation
    # fail-closed, blocking a third 10-share sell.
    with pytest.raises(V2PreSubmitBlocked) as third_exc:
        guard.submit_order(_order("sell", symbol="QQQ", quantity=10.0))
    assert third_exc.value.reason_codes == ("PAPER_SELL_REDUCTION_UNPROVEN",)
    assert len(delegate.submitted) == 2


def test_paper_sell_releases_exact_reservation_instance_under_concurrent_equal_sells() -> None:
    import threading

    first_started = threading.Event()
    allow_first_finish = threading.Event()

    class _ConcurrentDelegate(_Delegate):
        def __init__(self) -> None:
            super().__init__()
            self._lock = threading.Lock()
            self._calls = 0

        def submit_order(self, order: OrderIntent) -> ExecutionReport:
            with self._lock:
                self._calls += 1
                call_no = self._calls
                self.submitted.append(order)
            if call_no == 1:
                first_started.set()
                allow_first_finish.wait(timeout=5)
                return ExecutionReport(
                    symbol="QQQ",
                    side="sell",
                    quantity=5.0,
                    status="submitted",
                    broker_order_id="ord-first",
                )
            return ExecutionReport(
                symbol="QQQ",
                side="sell",
                quantity=5.0,
                status="rejected",
                broker_order_id=None,
            )

    clock = _Clock(NOW)
    snapshot = PaperPositionSnapshot(observed_at=NOW, positions={"QQQ": 10.0})
    delegate = _ConcurrentDelegate()
    guard = V2PreSubmitGuardedExecutionPort(
        delegate,
        config=_paper_config(),
        load_halt_marker=lambda: _clear_marker(clock.moment),
        load_heartbeat_observations=lambda: _healthy_observations(clock.moment),
        load_capital_scaling_decision=_loader(_no_new_risk_decision()),
        load_paper_positions=lambda: snapshot,
        now=clock,
    )

    errors: list[Exception] = []

    def run_first() -> None:
        try:
            guard.submit_order(_order("sell", symbol="QQQ", quantity=5.0))
        except Exception as exc:  # pragma: no cover - failure detail
            errors.append(exc)

    thread = threading.Thread(target=run_first)
    thread.start()
    assert first_started.wait(timeout=5)

    # Second identical 5-share sell at the exact same clock timestamp is rejected.
    rejected = guard.submit_order(_order("sell", symbol="QQQ", quantity=5.0))
    assert rejected.status == "rejected"

    # Let the first sell complete and attach broker_order_id="ord-first".
    allow_first_finish.set()
    thread.join(timeout=5)
    assert not errors

    # Once ord-first is reconciled, the remaining 5 shares must be sellable.
    snapshot = PaperPositionSnapshot(
        observed_at=NOW + timedelta(seconds=5),
        positions={"QQQ": 5.0},
        reconciled_order_ids=frozenset({"ord-first"}),
    )
    clock.moment = NOW + timedelta(seconds=5)
    third = guard.submit_order(_order("sell", symbol="QQQ", quantity=5.0))
    assert third.status == "rejected"
    assert len(delegate.submitted) == 3


def test_pilot_live_reloads_central_halt_before_downstream_delegation(
    tmp_path: Path,
) -> None:
    clock = _Clock(NOW)
    binding = _binding()
    record = _record_json(binding, max_capital="10000.00", max_loss="1000.00")
    store = build_pilot_cap_state_store(tmp_path / "pilot-halt.json")
    halt_state = {"marker": _clear_marker(NOW)}

    def facts_loader_that_flips_halt() -> PilotAccountFacts:
        # Owner asserts central halt while pilot cap is loading account facts.
        halt_state["marker"] = build_halt_marker(
            halted=True,
            reason="OWNER_HALT",
            updated_at=NOW,
        )
        return _facts(observed_at=NOW, deployed=0.0, sellable={"QQQ": 100.0})

    wiring = PilotLiveGuardWiring(
        binding=binding,
        delegate_account_id=PILOT_ACCOUNT,
        trusted_record_digest=pilot_cap_record_digest(record),
        load_record=_loader(record),
        load_facts=facts_loader_that_flips_halt,
        state_store=store,
        max_facts_age=timedelta(minutes=2),
        reservation_hold=timedelta(seconds=30),
    )
    delegate = _Delegate()
    guard = V2PreSubmitGuardedExecutionPort(
        delegate,
        config=_pilot_config(),
        load_halt_marker=lambda: halt_state["marker"],
        load_heartbeat_observations=_loader(_healthy_observations(NOW)),
        load_capital_scaling_decision=_loader(_normal_decision()),
        pilot_wiring=wiring,
        now=clock,
    )
    with pytest.raises(V2PreSubmitBlocked) as exc:
        guard.submit_order(_order("buy", symbol="QQQ", quantity=10.0, limit_price=100.0))
    assert exc.value.reason_codes == ("CENTRAL_HALT:OWNER_HALT",)
    assert delegate.submitted == []


def test_pilot_live_rechecks_v2_freshness_after_pilot_cap_io(tmp_path: Path) -> None:
    clock = _Clock(NOW)
    binding = _binding()
    record = _record_json(binding, max_capital="10000.00", max_loss="1000.00")
    store = build_pilot_cap_state_store(tmp_path / "pilot.json")

    def slow_facts_loader() -> PilotAccountFacts:
        # Advance past heartbeat_max_age while pilot cap loads fresh facts.
        clock.moment = NOW + timedelta(seconds=60)
        return _facts(observed_at=clock.moment, deployed=0.0, sellable={"QQQ": 100.0})

    wiring = PilotLiveGuardWiring(
        binding=binding,
        delegate_account_id=PILOT_ACCOUNT,
        trusted_record_digest=pilot_cap_record_digest(record),
        load_record=_loader(record),
        load_facts=slow_facts_loader,
        state_store=store,
        max_facts_age=timedelta(minutes=2),
        reservation_hold=timedelta(seconds=30),
    )
    delegate = _Delegate()
    guard = V2PreSubmitGuardedExecutionPort(
        delegate,
        config=_pilot_config(heartbeat_max_age=timedelta(minutes=2)),
        load_halt_marker=_loader(_clear_marker(NOW)),
        load_heartbeat_observations=_loader(_healthy_observations(NOW - timedelta(seconds=90))),
        load_capital_scaling_decision=_loader(_normal_decision()),
        pilot_wiring=wiring,
        now=clock,
    )
    with pytest.raises(V2PreSubmitBlocked) as exc:
        guard.submit_order(_order("buy", symbol="QQQ", quantity=10.0, limit_price=100.0))
    assert any(code.startswith("BROKER_HEARTBEAT:STALE_SOURCE:") for code in exc.value.reason_codes)
    assert delegate.submitted == []


def test_paper_sell_reconciled_snapshot_does_not_double_count_reservations() -> None:
    clock = _Clock(NOW)
    snapshot = PaperPositionSnapshot(
        observed_at=NOW,
        positions={"QQQ": 100.0},
    )
    delegate = _Delegate()
    guard = V2PreSubmitGuardedExecutionPort(
        delegate,
        config=_paper_config(paper_positions_max_age=timedelta(minutes=2)),
        load_halt_marker=lambda: _clear_marker(clock.moment),
        load_heartbeat_observations=lambda: _healthy_observations(clock.moment),
        load_capital_scaling_decision=_loader(_no_new_risk_decision()),
        load_paper_positions=lambda: snapshot,
        now=clock,
    )

    # First sell of 40/100 returns broker_order_id="ord-1".
    first_report = guard.submit_order(_order("sell", symbol="QQQ", quantity=40.0))
    assert first_report.broker_order_id == "ord-1"

    # A fresh snapshot 10s later already reflects ord-1 in pending_sell_quantities.
    # Remaining 60 must be sellable (not double-counted down to 20), while 61 blocks.
    clock.moment = NOW + timedelta(seconds=10)
    snapshot = PaperPositionSnapshot(
        observed_at=clock.moment,
        positions={"QQQ": 100.0},
        pending_sell_quantities={"QQQ": 40.0},
        reconciled_order_ids=frozenset({"ord-1"}),
    )
    with pytest.raises(V2PreSubmitBlocked) as over_exc:
        guard.submit_order(_order("sell", symbol="QQQ", quantity=61.0))
    assert over_exc.value.reason_codes == ("PAPER_SELL_REDUCTION_UNPROVEN",)

    second_report = guard.submit_order(_order("sell", symbol="QQQ", quantity=30.0))
    assert second_report.broker_order_id == "ord-2"

    # Another 10s later, ord-1 and ord-2 are both filled (positions reduced to 30).
    # Remaining 30 must be sellable without double-counting ord-2.
    clock.moment = NOW + timedelta(seconds=20)
    snapshot = PaperPositionSnapshot(
        observed_at=clock.moment,
        positions={"QQQ": 30.0},
        pending_sell_quantities={},
        reconciled_order_ids=frozenset({"ord-1", "ord-2"}),
    )
    with pytest.raises(V2PreSubmitBlocked) as over_filled_exc:
        guard.submit_order(_order("sell", symbol="QQQ", quantity=31.0))
    assert over_filled_exc.value.reason_codes == ("PAPER_SELL_REDUCTION_UNPROVEN",)

    third_report = guard.submit_order(_order("sell", symbol="QQQ", quantity=30.0))
    assert third_report.broker_order_id == "ord-3"
    assert len(delegate.submitted) == 3

    # An out-of-order older (yet still fresh) snapshot cannot be reused after
    # reconciliation pruned earlier reservations.
    snapshot = PaperPositionSnapshot(
        observed_at=NOW,
        positions={"QQQ": 100.0},
        pending_sell_quantities={},
        reconciled_order_ids=frozenset(),
    )
    with pytest.raises(V2PreSubmitBlocked) as older_exc:
        guard.submit_order(_order("sell", symbol="QQQ", quantity=10.0))
    assert older_exc.value.reason_codes == ("PAPER_SELL_REDUCTION_UNPROVEN",)
    assert len(delegate.submitted) == 3
