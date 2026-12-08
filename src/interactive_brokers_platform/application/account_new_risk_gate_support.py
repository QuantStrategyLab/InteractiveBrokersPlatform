"""IBKR adapter for QPK account-level NEW_RISK gate (fail-closed)."""

from __future__ import annotations

import json
import math
import os
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from quant_platform_kit.common.broker_new_risk_gate_helpers import (
    resolve_fuse_readback_inputs,
)
from quant_platform_kit.risk.account_new_risk_gate import (
    AccountNewRiskGateError,
    InjectedReconciliationSnapshot,
    NewRiskAdmissionResult,
    NewRiskDisposition,
    evaluate_new_risk_admission,
)
from quant_platform_kit.risk.contracts import RuntimeRiskLimits
from quant_platform_kit.risk.cycle_new_risk_health import (
    CycleNewRiskHealthEvidence,
    apply_cycle_new_risk_health_axes,
)
from quant_platform_kit.risk.production_drift_new_risk import (
    resolve_production_drift_status_from_store,
)

ACCOUNT_NEW_RISK_GATE_ENV = "ACCOUNT_NEW_RISK_GATE"
_FUSE_STATE_SOURCE_ENV_KEYS = ("FUSE_READBACK_STATE_PATH", "FUSE_READBACK_STATE_URI")
_FUSE_CONTROL_ENV_KEYS = (
    "FUSE_READBACK_MODE",
    "FUSE_TRADE_DATE",
    "FUSE_OBSERVE_UNTIL",
    *_FUSE_STATE_SOURCE_ENV_KEYS,
)
_MAX_DAILY_LOSS_ENV_KEYS = ("IBKR_MAX_DAILY_LOSS_USD", "MAX_DAILY_LOSS_USD")

_DEFAULT_STRATEGY_PROFILE = "soxl_soxx_trend_income"
_DEFAULT_DOMAIN = "us_equity"

# Minimal carrier for gate-only daily-loss axis; not a production RRL binding.
_DAILY_LOSS_LIMIT_CARRIER_SYMBOL = "SPY"

# A fallback broker measurement is valid for at most one short account-read cycle.
# Five minutes bounds reuse across delayed/restarted cycles; future dates never qualify.
BROKER_DRAWDOWN_MAX_AGE_SECONDS = 300
_DRAWDOWN_TIMESTAMP_KEY = "drawdown_from_peak_observed_at"

_cycle_snapshot: InjectedReconciliationSnapshot | None = None
_cycle_market_timezone: str | None = None
_cycle_has_explicit_fuse_readback: bool = False


def is_account_new_risk_gate_enabled() -> bool:
    """Production default on; set ACCOUNT_NEW_RISK_GATE=0 only for tests."""
    return str(os.environ.get(ACCOUNT_NEW_RISK_GATE_ENV, "") or "").strip() != "0"


_FUSE_TELEMETRY_KEYS = (
    "fuse_readback_effective_mode",
    "fuse_readback_would_block",
    "fuse_readback_reason_codes",
    "fuse_readback_observe_window_expired",
)


def _resolve_fuse_market_timezone(
    portfolio: Mapping[str, Any] | None = None,
    *,
    execution: Mapping[str, Any] | None = None,
) -> str:
    """Resolve authoritative market timezone from runtime config or explicit market metadata."""
    from interactive_brokers_platform.runtime_config_support import (
        market_default_settings,
        resolve_market,
    )

    if portfolio is not None:
        metadata = _mapping_or_empty(portfolio.get("metadata"))
        for source in (portfolio, metadata):
            explicit_tz = str(source.get("market_timezone") or "").strip()
            if explicit_tz:
                return explicit_tz
            explicit_market = str(source.get("market") or "").strip()
            if explicit_market:
                return market_default_settings(
                    resolve_market(explicit_market, account_group="")
                )["market_timezone"]
    if execution is not None:
        explicit_tz = str(_mapping_or_empty(execution).get("market_timezone") or "").strip()
        if explicit_tz:
            return explicit_tz
    env_tz = str(os.environ.get("IBKR_MARKET_TIMEZONE") or "").strip()
    if env_tz:
        return env_tz
    raw_target = str(
        os.environ.get("QSL_RUNTIME_TARGET_JSON") or os.environ.get("RUNTIME_TARGET_JSON") or ""
    ).strip()
    target_market = ""
    if raw_target:
        try:
            payload = json.loads(raw_target)
        except ValueError:
            payload = None
        if isinstance(payload, Mapping):
            target_tz = str(payload.get("market_timezone") or "").strip()
            if target_tz:
                return target_tz
            target_market = str(payload.get("market") or "").strip()
    market = resolve_market(
        os.environ.get("IBKR_MARKET") or target_market or os.environ.get("MARKET"),
        account_group=str(os.environ.get("ACCOUNT_GROUP") or ""),
    )
    return market_default_settings(market)["market_timezone"]


def _current_fuse_trade_date(
    portfolio: Mapping[str, Any] | None = None,
    *,
    execution: Mapping[str, Any] | None = None,
    market_timezone: str | None = None,
) -> str:
    """Return current trading date in the configured market timezone (fail-closed if invalid)."""
    tz_name = str(market_timezone or "").strip() or _resolve_fuse_market_timezone(
        portfolio, execution=execution
    )
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        return ""
    return datetime.now(tz).date().isoformat()


def fuse_telemetry_from_admission(admission: NewRiskAdmissionResult) -> dict[str, Any]:
    """Extract redacted FUSE-2 decision fields (including non-blocking observe telemetry)."""
    fuse_decision = getattr(admission, "fuse_decision", None)
    if fuse_decision is None:
        return {}
    return {
        "fuse_readback_effective_mode": fuse_decision.effective_mode,
        "fuse_readback_would_block": bool(fuse_decision.would_block),
        "fuse_readback_reason_codes": list(fuse_decision.reason_codes),
        "fuse_readback_observe_window_expired": bool(fuse_decision.observe_window_expired),
    }


def copy_fuse_telemetry(target: dict[str, Any], source: Mapping[str, Any] | None) -> None:
    """Copy non-blocking FUSE-2 telemetry fields when present."""
    if not isinstance(source, Mapping):
        return
    for key in _FUSE_TELEMETRY_KEYS:
        if key in source:
            target[key] = source[key]


def _snapshot_has_fuse_signal(snapshot: InjectedReconciliationSnapshot) -> bool:
    return (
        bool(snapshot.fuse_enabled)
        or snapshot.fuse_readback is not None
        or snapshot.fuse_trade_date is not None
        or snapshot.fuse_observe_until is not None
        or snapshot.fuse_mode != "enforce"
    )


def _resolve_fuse_inputs_for_portfolio(
    portfolio: Mapping[str, Any],
    projection: Mapping[str, Any],
    *,
    execution: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve FUSE-2 inputs with native/account readback precedence and market trade date."""
    metadata = _mapping_or_empty(portfolio.get("metadata"))
    projection_for_fuse = (
        {key: value for key, value in projection.items() if key != "fuse_readback"}
        if ("fuse_readback" in portfolio or "fuse_readback" in metadata)
        else projection
    )
    explicit_fuse_enabled = bool(
        portfolio.get("fuse_enabled") or metadata.get("fuse_enabled") or projection.get("fuse_enabled")
    )
    base = resolve_fuse_readback_inputs(portfolio, projection_for_fuse)
    if not base.get("fuse_enabled") and not explicit_fuse_enabled:
        return base
    resolved = resolve_fuse_readback_inputs(
        portfolio,
        projection_for_fuse,
        current_trade_date=_current_fuse_trade_date(portfolio, execution=execution),
    )
    if explicit_fuse_enabled:
        resolved["fuse_enabled"] = True
    return resolved


def is_fuse_readback_active(
    portfolio: Mapping[str, Any] | None = None,
    *,
    snapshot: InjectedReconciliationSnapshot | None = None,
) -> bool:
    """Return True when runtime FUSE controls or any FUSE readback input/signal is active."""
    if snapshot is not None and _snapshot_has_fuse_signal(snapshot):
        return True
    if portfolio is not None:
        projection = _mapping_or_empty(portfolio.get("account_new_risk_snapshot"))
        if _resolve_fuse_inputs_for_portfolio(portfolio, projection).get("fuse_enabled"):
            return True
    return any(str(os.environ.get(key) or "").strip() for key in _FUSE_CONTROL_ENV_KEYS)


def is_effective_new_risk_gate_enabled(
    portfolio: Mapping[str, Any] | None = None,
    *,
    snapshot: InjectedReconciliationSnapshot | None = None,
) -> bool:
    """ACCOUNT_NEW_RISK_GATE=0 cannot disable active FUSE-2 readback enforcement."""
    return is_account_new_risk_gate_enabled() or is_fuse_readback_active(
        portfolio, snapshot=snapshot
    )


def is_portfolio_loss_stoploss_enabled() -> bool:
    """Read the existing switch; absent or malformed values confer no exit authority."""
    try:
        return str(os.environ.get("PORTFOLIO_LOSS_STOPLOSS_ENABLED", "")).strip().lower() in {"1", "true", "yes", "on"}
    except Exception:
        return False


def _coerce_optional_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _risk_input(value: object, *, treat_none_as_invalid: bool = False) -> float | str | None:
    """Preserve invalidity without putting non-finite numbers into JSON."""
    if value is None:
        return "INVALID_RISK_INPUT" if treat_none_as_invalid else None
    number = _coerce_optional_float(value)
    return number if number is not None else "INVALID_RISK_INPUT"


def _positive_float_or_none(value: object) -> float | None:
    """Accept only finite positive numbers; never invent a production default."""
    number = _coerce_optional_float(value)
    if number is None or number <= 0.0:
        return None
    return number


def _mapping_or_empty(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


_EQUITY_PORTFOLIO_KEYS = (
    "account_equity_usd",
    "total_equity",
    "total_strategy_equity",
    "equity",
)


def _resolve_equity_usd(
    portfolio: Mapping[str, Any],
    projection: Mapping[str, Any],
    execution: Mapping[str, Any] | None,
) -> float | None:
    for key in _EQUITY_PORTFOLIO_KEYS:
        if key in portfolio:
            return _positive_float_or_none(portfolio[key])
    if "equity_usd" in projection:
        return _positive_float_or_none(projection["equity_usd"])
    if execution is not None:
        return _positive_float_or_none(execution.get("portfolio_total_equity"))
    return None


def _copy_drawdown_timestamp(target: dict[str, Any], source: Mapping[str, Any]) -> None:
    """Keep a drawdown reading paired only with its own observation timestamp."""
    target.pop(_DRAWDOWN_TIMESTAMP_KEY, None)
    if _DRAWDOWN_TIMESTAMP_KEY in source:
        target[_DRAWDOWN_TIMESTAMP_KEY] = source[_DRAWDOWN_TIMESTAMP_KEY]


def _resolve_unknown_pending(portfolio: Mapping[str, Any], projection: Mapping[str, Any]) -> bool:
    """Any explicit unsafe or unknown signal blocks, regardless of its source."""
    return any(
        source["unknown_pending_orders"] is not False
        for source in (portfolio, _mapping_or_empty(portfolio.get("metadata")), projection)
        if "unknown_pending_orders" in source
    )


def _resolve_durable_breaker_open(portfolio: Mapping[str, Any], projection: Mapping[str, Any]) -> bool:
    """Only an explicit durable OPEN state trips the breaker; absence is never OPEN."""
    for source in (projection, portfolio, _mapping_or_empty(portfolio.get("metadata"))):
        if "durable_circuit_breaker_state" not in source:
            continue
        value = source["durable_circuit_breaker_state"]
        if not isinstance(value, str) or value.strip().upper() != "CLOSED":
            return True
    return False


def build_account_new_risk_snapshot(
    portfolio: Mapping[str, Any],
    *,
    execution: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a cycle-health projection from evidence available this cycle.

    Explicit unsafe native facts and failed cycle evidence cannot be overridden
    by a strategy projection. Missing optional axes remain optional; supplied
    invalid values remain invalid for the downstream fail-closed validator.
    """
    projection = dict(_mapping_or_empty(portfolio.get("account_new_risk_snapshot")))
    equity_usd = _resolve_equity_usd(portfolio, projection, execution)
    evidence = CycleNewRiskHealthEvidence(
        observation_ok=equity_usd is not None,
        unknown_pending=_resolve_unknown_pending(portfolio, projection),
        durable_breaker_open=_resolve_durable_breaker_open(portfolio, projection),
    )
    projection = apply_cycle_new_risk_health_axes(projection, evidence)
    if not evidence.observation_ok:
        projection["observation_status"] = "UNAVAILABLE"
    if evidence.unknown_pending:
        projection["reconciliation_status"] = "UNVERIFIED"
    if evidence.durable_breaker_open or evidence.unknown_pending:
        projection["circuit_breaker_state"] = "OPEN"
    for key, healthy in (("observation_status", "COMPLETE"),
                         ("reconciliation_status", "VERIFIED"),
                         ("circuit_breaker_state", "CLOSED")):
        if key in portfolio and portfolio[key] != healthy:
            projection[key] = portfolio[key]
    projection["equity_usd"] = equity_usd
    for key in ("peak_equity_usd", "realized_vol"):
        if key in portfolio:
            projection[key] = _risk_input(portfolio[key], treat_none_as_invalid=True)
        elif key in projection:
            projection[key] = _risk_input(projection[key])
    if "drawdown_from_peak" in portfolio:
        # A timestamp belongs to its own measurement, never another source's cache.
        _copy_drawdown_timestamp(projection, portfolio)
    native_drawdown = _coerce_optional_float(portfolio.get("drawdown_from_peak"))
    if native_drawdown is not None and native_drawdown >= 0.0:
        # Keep the current account read's explicit float exactly as main does.
        # Only strategy/metadata caches need a fresh NAV/peak recomputation.
        drawdown = native_drawdown
    elif ("peak_equity_usd" in portfolio and "drawdown_from_peak" not in portfolio
          and "drawdown_from_peak" not in projection):
        # Native peak-only reads retain main's absent explicit axis and QPK's
        # ratio-first calculation; no cached drawdown needs replacement.
        return projection
    else:
        drawdown = _resolve_drawdown_from_peak(
            equity_usd=equity_usd,
            peak_equity_usd=_coerce_optional_float(projection.get("peak_equity_usd")),
            explicit_source=portfolio if "drawdown_from_peak" in portfolio else projection,
            observed_at=projection.get(_DRAWDOWN_TIMESTAMP_KEY),
        )
    projection["drawdown_from_peak"] = drawdown
    if drawdown is None:
        # Reuse the existing unavailable-observation gate; None is UNKNOWN, not zero.
        projection["observation_status"] = "UNAVAILABLE"
    return projection


def build_portfolio_from_account_values(
    account_values: Mapping[str, Any],
    *,
    signal_metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Project a portfolio dict from an existing IBKR account_values read."""
    metadata = _mapping_or_empty(signal_metadata)
    portfolio: dict[str, Any] = {
        "total_equity": _coerce_optional_float(account_values.get("account_equity_usd", account_values.get("equity"))),
    }
    for key in ("unknown_pending_orders", "durable_circuit_breaker_state",
                "observation_status", "reconciliation_status", "circuit_breaker_state", "production_drift_status", "daily_loss_usd",
                "fuse_enabled", "fuse_readback", "fuse_trade_date", "fuse_mode", "fuse_observe_until",
                "market_timezone", "market"):
        if key in account_values:
            portfolio[key] = account_values[key]
        elif key in metadata:
            portfolio[key] = metadata[key]
    for key in ("peak_equity_usd", "drawdown_from_peak", "realized_vol"):
        if key in account_values:
            portfolio[key] = account_values[key]
    if "drawdown_from_peak" in account_values:
        _copy_drawdown_timestamp(portfolio, account_values)
    elif _DRAWDOWN_TIMESTAMP_KEY in account_values:
        portfolio[_DRAWDOWN_TIMESTAMP_KEY] = account_values[_DRAWDOWN_TIMESTAMP_KEY]
    projection = dict(_mapping_or_empty(metadata.get("account_new_risk_snapshot")))
    for key in ("peak_equity_usd", "realized_vol"):
        if key not in account_values and key in metadata:
            projection[key] = metadata[key]
    if "drawdown_from_peak" not in account_values and "drawdown_from_peak" in metadata:
        # Keep late metadata copies in the cache path, including their own timestamp.
        projection["drawdown_from_peak"] = metadata["drawdown_from_peak"]
        _copy_drawdown_timestamp(projection, metadata)
    # Facts from the native account read outrank a strategy's older projection.
    projection["equity_usd"] = portfolio["total_equity"]
    if "peak_equity_usd" in account_values and "drawdown_from_peak" not in account_values:
        projection.pop("drawdown_from_peak", None)
    for key in ("peak_equity_usd", "drawdown_from_peak"):
        if key in account_values:
            projection[key] = account_values[key]
    portfolio["account_new_risk_snapshot"] = build_account_new_risk_snapshot(
        {
            **portfolio,
            "account_new_risk_snapshot": projection,
        }
    )
    for key in ("peak_equity_usd", "realized_vol"):
        if key not in portfolio and key in metadata:
            portfolio[key] = metadata[key]
    # Derived values stay in the projection so a rebuild cannot mistake a cache
    # for a native measurement and bypass NAV/peak or timestamp revalidation.
    return portfolio


def _resolve_text_from_sources(
    sources: tuple[Mapping[str, Any], ...],
    keys: tuple[str, ...],
    *,
    env_key: str,
    default: str,
) -> str:
    for source in sources:
        value = next((source.get(key) for key in keys if source.get(key)), None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    env = str(os.environ.get(env_key) or "").strip()
    return env or default


def _resolve_strategy_profile(portfolio: Mapping[str, Any], projection: Mapping[str, Any]) -> str:
    return _resolve_text_from_sources(
        (projection, portfolio, _mapping_or_empty(portfolio.get("metadata"))),
        ("strategy_profile",),
        env_key="STRATEGY_PROFILE",
        default=_DEFAULT_STRATEGY_PROFILE,
    )


def _resolve_domain(portfolio: Mapping[str, Any], projection: Mapping[str, Any]) -> str:
    return _resolve_text_from_sources(
        (projection, portfolio, _mapping_or_empty(portfolio.get("metadata"))),
        ("strategy_domain", "domain"),
        env_key="STRATEGY_DOMAIN",
        default=_DEFAULT_DOMAIN,
    )


def _resolve_production_drift_status(
    portfolio: Mapping[str, Any], projection: Mapping[str, Any]
) -> str | None:
    """Prefer explicit inject; else read-only PerformanceStore (Policy A). Fail-soft on store errors."""
    for source in (portfolio, projection, _mapping_or_empty(portfolio.get("metadata"))):
        raw = source.get("production_drift_status")
        if raw is not None and raw != "":
            return str(raw).strip()
    return resolve_production_drift_status_from_store(
        strategy_profile=_resolve_strategy_profile(portfolio, projection),
        domain=_resolve_domain(portfolio, projection),
    )


def _resolve_drawdown_from_peak(
    *,
    equity_usd: float | None,
    peak_equity_usd: float | None,
    explicit_source: Mapping[str, Any],
    observed_at: object = None,
) -> float | None:
    if equity_usd is not None and equity_usd > 0.0 and peak_equity_usd is not None and peak_equity_usd > 0.0:
        # Difference-first reproduces native 40,000/50,000 -> 0.2 exactly.
        # Never inspect a cached/broker value when the account read can derive DD.
        return max(0.0, (peak_equity_usd - equity_usd) / peak_equity_usd)
    if not isinstance(observed_at, str):
        return None
    try:
        measured_at = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
        if measured_at.tzinfo is None:
            return None
        age = (datetime.now(timezone.utc) - measured_at).total_seconds()
    except (ValueError, TypeError, OverflowError):
        return None
    if not 0 <= age <= BROKER_DRAWDOWN_MAX_AGE_SECONDS:
        return None
    broker_drawdown = _coerce_optional_float(explicit_source.get("drawdown_from_peak"))
    return broker_drawdown if broker_drawdown is not None and broker_drawdown >= 0.0 else None


def _resolve_explicit_daily_loss_usd(
    projection: Mapping[str, Any],
    portfolio: Mapping[str, Any],
    execution: Mapping[str, Any] | None,
) -> float | None:
    """Pass through an explicit daily_loss_usd fact only; never invent one."""
    for source in (portfolio, projection, _mapping_or_empty(execution)):
        if "daily_loss_usd" in source:
            return _coerce_optional_float(source.get("daily_loss_usd"))
    return None


def _max_daily_loss_from_runtime_target_json() -> float | None:
    """Read max_daily_loss_usd from RUNTIME_TARGET_JSON when present; soft-omit on errors."""
    raw_target = os.environ.get("RUNTIME_TARGET_JSON")
    if raw_target is None or not str(raw_target).strip():
        return None
    try:
        payload = json.loads(raw_target)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    policy = payload.get("runtime_risk_limits")
    if not isinstance(policy, dict) or "max_daily_loss_usd" not in policy:
        return None
    return _positive_float_or_none(policy.get("max_daily_loss_usd"))


def resolve_max_daily_loss_usd(
    portfolio: Mapping[str, Any] | None = None,
) -> float | None:
    """Resolve an explicit max_daily_loss_usd; omit the axis when unset.

    Priority: account_new_risk_snapshot / portfolio key → RUNTIME_TARGET_JSON →
    IBKR_MAX_DAILY_LOSS_USD / MAX_DAILY_LOSS_USD. No approved production default.
    """
    if portfolio is not None:
        projection = _mapping_or_empty(portfolio.get("account_new_risk_snapshot"))
        for source in (projection, portfolio):
            if "max_daily_loss_usd" in source:
                return _positive_float_or_none(source.get("max_daily_loss_usd"))
    policy_limit = _max_daily_loss_from_runtime_target_json()
    if policy_limit is not None:
        return policy_limit
    for key in _MAX_DAILY_LOSS_ENV_KEYS:
        raw = os.environ.get(key)
        if raw is None or not str(raw).strip():
            continue
        limit = _positive_float_or_none(raw)
        if limit is not None:
            return limit
    return None


def runtime_risk_limits_for_daily_loss_axis(
    max_daily_loss_usd: float | None,
) -> RuntimeRiskLimits | None:
    """Build admission-only limits carrying ``max_daily_loss_usd``, or omit.

    SPY/1.0 caps are a minimal legal RuntimeRiskLimits carrier for the gate only —
    not a production RRL binding and not an exposure raise.
    """
    if max_daily_loss_usd is None:
        return None
    symbol = _DAILY_LOSS_LIMIT_CARRIER_SYMBOL
    return RuntimeRiskLimits(
        allowed_symbols=(symbol,),
        product_leverage_factors={symbol: 1},
        nominal_caps={symbol: 1.0},
        total_nominal_exposure_cap=1.0,
        total_effective_exposure_cap=1.0,
        max_positions=1,
        max_daily_loss_usd=max_daily_loss_usd,
    )


def build_snapshot_from_portfolio(
    portfolio: Mapping[str, Any],
    *,
    execution: Mapping[str, Any] | None = None,
) -> InjectedReconciliationSnapshot:
    """Project an injected reconciliation snapshot from an existing portfolio read."""
    projection = build_account_new_risk_snapshot(portfolio, execution=execution)
    fuse_inputs = _resolve_fuse_inputs_for_portfolio(portfolio, projection, execution=execution)
    return InjectedReconciliationSnapshot(
        observation_status=str(projection.get("observation_status") or "UNAVAILABLE"),
        reconciliation_status=str(projection.get("reconciliation_status") or "UNVERIFIED"),
        circuit_breaker_state=str(projection.get("circuit_breaker_state") or "OPEN"),
        equity_usd=_coerce_optional_float(projection.get("equity_usd")),
        peak_equity_usd=_risk_input(projection.get("peak_equity_usd")),
        drawdown_from_peak=_risk_input(projection.get("drawdown_from_peak")),
        realized_vol=_risk_input(projection.get("realized_vol")),
        production_drift_status=_resolve_production_drift_status(portfolio, projection),
        daily_loss_usd=_resolve_explicit_daily_loss_usd(projection, portfolio, execution),
        fuse_enabled=bool(fuse_inputs["fuse_enabled"]),
        fuse_readback=fuse_inputs["fuse_readback"],
        fuse_trade_date=fuse_inputs["fuse_trade_date"],
        fuse_mode=fuse_inputs["fuse_mode"],
        fuse_observe_until=fuse_inputs["fuse_observe_until"],
        legacy_new_risk_switch_enabled=is_account_new_risk_gate_enabled(),
    )


def _fail_closed_admission(reason_code: str) -> NewRiskAdmissionResult:
    return NewRiskAdmissionResult(
        disposition=NewRiskDisposition.NEW_RISK_PROHIBITED,
        reason_codes=(reason_code,),
    )


def _evaluate_snapshot_fail_closed(
    snapshot: InjectedReconciliationSnapshot,
    *,
    portfolio: Mapping[str, Any] | None = None,
) -> NewRiskAdmissionResult:
    try:
        limits = runtime_risk_limits_for_daily_loss_axis(resolve_max_daily_loss_usd(portfolio))
        return evaluate_new_risk_admission(snapshot, limits)
    except AccountNewRiskGateError:
        return _fail_closed_admission("SNAPSHOT_VALIDATION_FAIL_CLOSED")


def evaluate_portfolio_new_risk_admission(
    portfolio: Mapping[str, Any],
    *,
    execution: Mapping[str, Any] | None = None,
) -> NewRiskAdmissionResult:
    try:
        snapshot = build_snapshot_from_portfolio(portfolio, execution=execution)
    except AccountNewRiskGateError:
        return _fail_closed_admission("SNAPSHOT_VALIDATION_FAIL_CLOSED")
    return _evaluate_snapshot_fail_closed(snapshot, portfolio=portfolio)


def evaluate_account_values_new_risk_admission(
    account_values: Mapping[str, Any],
    *,
    signal_metadata: Mapping[str, Any] | None = None,
) -> NewRiskAdmissionResult:
    portfolio = build_portfolio_from_account_values(account_values, signal_metadata=signal_metadata)
    return evaluate_portfolio_new_risk_admission(portfolio)


def new_risk_buy_prohibited(result: NewRiskAdmissionResult) -> bool:
    return result.disposition == NewRiskDisposition.NEW_RISK_PROHIBITED


def evaluate_persistent_account_new_risk_admission(
    account_values: Mapping[str, Any], *, signal_metadata=None, session=None,
) -> NewRiskAdmissionResult:
    """Restore OPEN before admission and record a breach before any cycle return.

    The existing physical-account journal is the authority. Missing capability,
    corruption, conflicting creates and failed readbacks prohibit new risk.
    There is deliberately no reset consumer or recovery-based clear.
    """
    portfolio = build_portfolio_from_account_values(account_values, signal_metadata=signal_metadata)
    admission = evaluate_portfolio_new_risk_admission(portfolio)
    try:
        from quant_platform_kit.common.execution_state import AccountSubmissionSession
        if not isinstance(session, AccountSubmissionSession) or not callable(getattr(session, "record_circuit_breaker_open", None)):
            raise RuntimeError("persistent breaker capability unavailable")
        if admission.hard_brake_triggered:
            session.record_circuit_breaker_open(snapshot=build_snapshot_from_portfolio(portfolio))
        state = session.read_state()
        if type(state.get("circuit_breaker_open")) is not bool:
            raise RuntimeError("persistent breaker readback unavailable")
        if not state["circuit_breaker_open"]:
            return admission
        reason = "CIRCUIT_BREAKER_OPEN"
    except Exception:
        reason = "PERSISTENT_BREAKER_UNAVAILABLE"
    return replace(
        admission, disposition=NewRiskDisposition.NEW_RISK_PROHIBITED,
        reason_codes=tuple(dict.fromkeys((*admission.reason_codes, reason))),
    )


def scale_targets_for_admission(target_weights, admission, *, snapshot=None):
    """Exclude drawdown sizing without exit authority; retain capital/vol sizing."""
    scale = admission.combined_scale
    if not is_portfolio_loss_stoploss_enabled():
        # Keep the original admission and persisted OPEN authoritative for buys.
        # Reuse the same cycle facts, omitting only the drawdown axis for targets.
        scale = None
        if snapshot is not None:
            try:
                sizing = evaluate_new_risk_admission(replace(
                    snapshot, peak_equity_usd=None, drawdown_from_peak=None,
                ))
                scale = sizing.combined_scale
            except AccountNewRiskGateError:
                pass  # Unknown sizing cannot confer exit authority.
    return apply_combined_scale_to_target_weights(target_weights, scale)


def apply_combined_scale_to_target_weights(
    target_weights: Mapping[str, Any] | None,
    combined_scale: float | None,
) -> dict[str, float]:
    """Shrink target weights by admission combined_scale; omit when scale missing."""
    from quant_platform_kit.risk.capital_risk_envelope import apply_combined_scale_to_targets

    return apply_combined_scale_to_targets(target_weights, combined_scale)



_ATTENTION_PLATFORM = "ibkr"
_OPERATIONAL_UNCERTAIN_REASONS = frozenset(
    {
        "EQUITY_UNKNOWN_FAIL_CLOSED",
        "SNAPSHOT_VALIDATION_FAIL_CLOSED",
        "RECONCILIATION_NOT_VERIFIED",
        "CIRCUIT_BREAKER_OPEN",
        "UNKNOWN_PENDING_ORDERS",
        "FUSE_READBACK_MISSING_FAIL_CLOSED",
        "FUSE_READBACK_STALE_FAIL_CLOSED",
        "FUSE_READBACK_INVALID_FAIL_CLOSED",
        "FUSE_READBACK_MODE_INVALID_FAIL_CLOSED",
        "FUSE_OBSERVE_WINDOW_INVALID_FAIL_CLOSED",
    }
)
_attention_sent_keys: set[str] = set()


def _resolve_attention_account_alias(
    portfolio: Mapping[str, Any],
    execution: Mapping[str, Any] | None,
) -> str:
    for source in (
        portfolio,
        _mapping_or_empty(portfolio.get("metadata")),
        _mapping_or_empty(execution),
    ):
        for key in ("account_alias", "account_hash", "account_id", "account"):
            value = source.get(key)
            if value is not None and str(value).strip():
                text = str(value).strip()
                return text[-8:] if len(text) > 8 else text
    for env_key in ("IBKR_ACCOUNT_ID", "ACCOUNT_ALIAS", "RUNTIME_CONTROL_ACCOUNT_KEY", "ACCOUNT_GROUP"):
        env_alias = str(os.environ.get(env_key) or "").strip()
        if env_alias:
            return env_alias[-8:] if len(env_alias) > 8 else env_alias
    return "unknown"


def maybe_publish_attention_for_admission(
    admission: NewRiskAdmissionResult,
    *,
    portfolio: Mapping[str, Any],
    execution: Mapping[str, Any] | None = None,
    snapshot: InjectedReconciliationSnapshot | None = None,
    occurred_at: Any | None = None,
    run_url: str | None = None,
    dry_run_only: bool = False,
    include_guard_reasons: bool | None = None,
    telegram_sender: Any | None = None,
    log_message: Any = print,
) -> Mapping[str, int]:
    """Publish ACTION/HALT attention when NEW_RISK / ops axes require a page.

    Dedupes on transition keys within the process. When ``dry_run_only`` is True,
    routine non-HALT ACTION pages are suppressed while HALT emergencies and
    ``PRODUCTION_DRIFT_CRITICAL`` incidents still page. Never grants live, raises
    RRL, or invents daily-loss facts.
    """

    try:
        from quant_platform_kit.risk.attention import (
            AttentionAxes,
            evaluate_attention,
            resolve_mandate_dd_budget,
        )
        from quant_platform_kit.risk.attention_notify import publish_attention_telegram_transition
    except ImportError:
        try:
            log_message("attention_telegram_skipped reason=attention_api_unavailable")
        except TypeError:
            log_message("attention_telegram_skipped reason=attention_api_unavailable", flush=True)
        return {"sent": 0, "skipped": 1, "failed": 0}

    reasons = tuple(admission.reason_codes or ())
    prohibited = new_risk_buy_prohibited(admission)
    operational_uncertain = any(code in _OPERATIONAL_UNCERTAIN_REASONS for code in reasons)
    profile = _resolve_strategy_profile(
        portfolio,
        _mapping_or_empty(portfolio.get("account_new_risk_snapshot")),
    )
    drawdown = None if snapshot is None else snapshot.drawdown_from_peak
    decision = evaluate_attention(
        AttentionAxes(
            new_risk_prohibited=True if prohibited else None,
            operational_uncertain=True if operational_uncertain else None,
            drawdown_from_peak=drawdown,
            mandate_dd_budget=resolve_mandate_dd_budget(profile),
        )
    )
    if dry_run_only and decision.level.value != "halt" and "PRODUCTION_DRIFT_CRITICAL" not in reasons:
        return {"sent": 0, "skipped": 1, "failed": 0}
    account_alias = _resolve_attention_account_alias(portfolio, execution)
    from interactive_brokers_platform.notifications.unified_adapter import (
        attention_run_context,
        enabled as unified_enabled,
        publish_risk_attention,
    )
    use_guard_reasons = bool(unified_enabled()) if include_guard_reasons is None else bool(include_guard_reasons)
    run_ctx = attention_run_context(execution=execution) if use_guard_reasons else {}
    effective_occurred_at = occurred_at if occurred_at is not None else run_ctx.get("occurred_at")
    effective_run_url = run_url if run_url is not None else run_ctx.get("run_url")

    def _publish_transition(**extra: Any) -> Mapping[str, int]:
        return publish_attention_telegram_transition(
            decision=decision,
            platform=_ATTENTION_PLATFORM,
            account_alias=account_alias,
            strategy_profile=profile,
            guard_reason_codes=reasons if use_guard_reasons else (),
            occurred_at=effective_occurred_at,
            run_url=effective_run_url,
            previous_level=None,
            telegram_sender=telegram_sender,
            log_message=log_message,
            **extra,
        )

    if unified_enabled():
        return publish_risk_attention(
            decision,
            _publish_transition,
            profile=profile,
            reasons=reasons,
            recovery_proven=admission.disposition == NewRiskDisposition.ALLOW_NEW_RISK and not operational_uncertain,
        )
    return _publish_transition(
        already_sent_keys=list(_attention_sent_keys),
        record_sent_key=_attention_sent_keys.add,
    )


def reset_attention_sent_keys_for_tests() -> None:
    _attention_sent_keys.clear()


def get_cycle_snapshot() -> InjectedReconciliationSnapshot | None:
    return _cycle_snapshot


def _portfolio_has_explicit_fuse_readback(portfolio: Mapping[str, Any] | None) -> bool:
    if not isinstance(portfolio, Mapping):
        return False
    if "fuse_readback" in portfolio:
        return True
    for nested_key in ("metadata", "account_new_risk_snapshot"):
        nested = portfolio.get(nested_key)
        if isinstance(nested, Mapping) and "fuse_readback" in nested:
            return True
    return False


def set_cycle_snapshot(
    snapshot: InjectedReconciliationSnapshot | None,
    *,
    portfolio: Mapping[str, Any] | None = None,
    market_timezone: str | None = None,
    has_explicit_fuse_readback: bool | None = None,
) -> None:
    global _cycle_snapshot, _cycle_market_timezone, _cycle_has_explicit_fuse_readback
    _cycle_snapshot = snapshot
    if snapshot is None:
        _cycle_market_timezone = None
        _cycle_has_explicit_fuse_readback = False
        return
    if has_explicit_fuse_readback is not None:
        _cycle_has_explicit_fuse_readback = bool(has_explicit_fuse_readback)
    elif portfolio is not None:
        _cycle_has_explicit_fuse_readback = _portfolio_has_explicit_fuse_readback(portfolio)
    else:
        _cycle_has_explicit_fuse_readback = snapshot.fuse_readback is not None
    if market_timezone is not None:
        _cycle_market_timezone = market_timezone
    elif portfolio is not None:
        _cycle_market_timezone = _resolve_fuse_market_timezone(portfolio)
    else:
        _cycle_market_timezone = None


@contextmanager
def account_new_risk_gate_cycle(
    account_values: Mapping[str, Any],
    *,
    signal_metadata: Mapping[str, Any] | None = None,
):
    """Bind one account_values projection for the current execution cycle."""
    previous = _cycle_snapshot
    previous_tz = _cycle_market_timezone
    previous_explicit = _cycle_has_explicit_fuse_readback
    portfolio = build_portfolio_from_account_values(account_values, signal_metadata=signal_metadata)
    set_cycle_snapshot(
        build_snapshot_from_portfolio(portfolio),
        portfolio=portfolio,
        has_explicit_fuse_readback=_portfolio_has_explicit_fuse_readback(portfolio),
    )
    try:
        yield
    finally:
        set_cycle_snapshot(
            previous,
            market_timezone=previous_tz,
            has_explicit_fuse_readback=previous_explicit,
        )


def evaluate_cycle_new_risk_admission() -> NewRiskAdmissionResult:
    if _cycle_snapshot is None:
        return _fail_closed_admission("EQUITY_UNKNOWN_FAIL_CLOSED")
    snapshot = _cycle_snapshot
    runtime_inputs = resolve_fuse_readback_inputs(
        {}, {}, current_trade_date=_current_fuse_trade_date(market_timezone=_cycle_market_timezone)
    )
    env_fuse_active = any(str(os.environ.get(key) or "").strip() for key in _FUSE_CONTROL_ENV_KEYS)
    env_state_source_active = any(
        str(os.environ.get(key) or "").strip() for key in _FUSE_STATE_SOURCE_ENV_KEYS
    )
    legacy_enabled = snapshot.legacy_new_risk_switch_enabled if is_account_new_risk_gate_enabled() else False
    if env_fuse_active or _snapshot_has_fuse_signal(snapshot):
        fuse_readback = (
            runtime_inputs["fuse_readback"]
            if (env_state_source_active and not _cycle_has_explicit_fuse_readback)
            else snapshot.fuse_readback
        )
        snapshot = replace(
            snapshot,
            fuse_enabled=True,
            fuse_readback=fuse_readback,
            fuse_trade_date=runtime_inputs["fuse_trade_date"],
            fuse_mode=runtime_inputs["fuse_mode"],
            fuse_observe_until=runtime_inputs["fuse_observe_until"],
            legacy_new_risk_switch_enabled=legacy_enabled,
        )
    elif legacy_enabled != snapshot.legacy_new_risk_switch_enabled:
        snapshot = replace(snapshot, legacy_new_risk_switch_enabled=legacy_enabled)
    return _evaluate_snapshot_fail_closed(snapshot)
