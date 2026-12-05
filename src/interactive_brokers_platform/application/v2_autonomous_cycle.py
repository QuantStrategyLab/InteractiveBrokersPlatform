"""Standalone, opt-in autonomous V2 paper cycle orchestrator.

Wires private HWM, scaling, and create-only claim stores to the isolated paper
service and HB1 guard with zero Console/Daily Digest/AI imports.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json, math, re
from typing import Any

from quant_platform_kit.common.ports import ExecutionPort
from quant_platform_kit.risk import FlowAdjustedHwmState, load_v2_policy
from quant_platform_kit.risk.capital_scaling import CapitalScalingState
from interactive_brokers_platform.application._v2_paper_config import (
    V2PaperServiceConfig, V2QuoteSnapshot, _PAPER_ACCOUNT_RE, _is_positive_finite_number, _service_name_errors,
)
from interactive_brokers_platform.application.v2_paper_service import (
    _ACCEPTED_ORDER_STATUSES as _ACCEPTED,
    V2PaperCycleExecutionResult,
    V2PaperCyclePlan,
    execute_v2_paper_cycle,
    plan_v2_paper_cycle,
)
from interactive_brokers_platform.application.v2_paper_state_store import (
    GcsV2CycleClaimStore, GcsV2HwmStateStore, V2CycleClaim, V2PersistedState, V2StateStoreError,
    build_interrupt_recovery_receipt, compute_intents_digest,
)

_TIERS = frozenset({"BALANCED_COMPOUNDING", "GROWTH_COMPOUNDING"})
_SCALING_SCHEMA, _DATE_RE = "qsl.v2_scaling_state.v1", re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MISSING = object()


@dataclass(frozen=True)
class V2PersistedScalingState:
    """Durable capital-scaling checkpoint persisted alongside signal_date."""

    state: CapitalScalingState
    signal_date: str
    updated_at: str = ""


def _valid_date(v: object) -> bool:
    try:
        return isinstance(v, str) and bool(_DATE_RE.fullmatch(v)) and bool(datetime.fromisoformat(v))
    except ValueError:
        return False


def _order_type(v: str) -> str: return {"mkt": "market", "lmt": "limit"}.get(v.lower(), v.lower())


def _field(src: object, name: str, default: object = _MISSING) -> object:
    val = src.get(name, _MISSING) if isinstance(src, Mapping) else getattr(src, name, _MISSING)
    if val is not _MISSING: return val
    if default is _MISSING: raise ValueError(f"missing dependency field: {name}")
    return default


def _preview(plan: V2PaperCyclePlan | None) -> tuple[dict[str, Any], ...]:
    return () if plan is None else tuple(
        {"symbol": i.symbol, "side": i.side, "quantity": i.quantity, "order_type": i.order_type, "limit_price": i.limit_price}
        for i in plan.order_intents
    )


def _quotes(value: object) -> Mapping[str, V2QuoteSnapshot] | None:
    if value is None: return None
    if not isinstance(value, Mapping): raise ValueError("invalid quotes")
    out: dict[str, V2QuoteSnapshot] = {}
    for s, item in value.items():
        if isinstance(item, V2QuoteSnapshot): out[s] = item
        elif isinstance(item, Mapping): out[s] = V2QuoteSnapshot(s, item.get("bid_usd", item.get("bid")), item.get("ask_usd", item.get("ask")))  # type: ignore[arg-type]
        else: out[s] = V2QuoteSnapshot(s, getattr(item, "bid_usd", None), getattr(item, "ask_usd", None))  # type: ignore[arg-type]
    return out


def _hwm_state(s: V2PersistedState) -> FlowAdjustedHwmState:
    return FlowAdjustedHwmState(
        s.equity_usd, s.governed_hwm_usd, 0.0, s.twr_index, s.twr_peak_index,
        s.bankroll_twr_index, s.bankroll_twr_peak_index, s.underwater_sessions,
    )


def _stamp(now: Callable[[], datetime]) -> str:
    m = now()
    if not isinstance(m, datetime) or m.tzinfo is None or m.utcoffset() is None: raise ValueError("invalid now")
    return m.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _planning_spec(risk_tier: str, *, require_frozen: bool = True):
    spec = load_v2_policy()
    if require_frozen:
        spec.require_frozen()
    spec.capital_scaling_config(risk_tier)
    return spec


def _is_definitive_unsubmitted(r: object) -> bool:
    oid = getattr(r, "broker_order_id", None)
    if (isinstance(oid, str) and oid.strip()) or str(getattr(r, "status", "") or "").strip().lower() not in ("rejected", "skipped"):
        return False
    filled = getattr(r, "filled_quantity", None)
    if filled is None: return True
    if isinstance(filled, bool): return False
    try: return math.isfinite(float(filled)) and float(filled) == 0.0
    except (TypeError, ValueError): return False


def _sanitize_execution(res: V2PaperCycleExecutionResult | None) -> V2PaperCycleExecutionResult | None:
    if res is None: return None
    return replace(
        res,
        submitted_reports=tuple(replace(r, raw_payload=None) for r in res.submitted_reports),
        rejected_reports=tuple(replace(r, raw_payload=None) for r in res.rejected_reports),
    )


def _execution_reason(res: V2PaperCycleExecutionResult) -> str:
    reasons = res.blocked_decisions[0].reason_codes if res.blocked_decisions else res.session_rejected_reasons
    if reasons: return str(reasons[0]).split(":", 1)[0] or "execution_blocked"
    if any(not _is_definitive_unsubmitted(r) for r in res.rejected_reports): return "uncertain_execution_outcome"
    return "broker_rejected" if res.rejected_reports else "execution_blocked"


class _TrackingExecutionPort:
    """Wrap ExecutionPort to count confirmed/uncertain submissions across exceptions."""

    def __init__(self, inner: ExecutionPort) -> None:
        self._inner, self.submitted_count, self.has_uncertain_outcome = inner, 0, False

    def submit_order(self, order: Any) -> Any:
        try: report = self._inner.submit_order(order)
        except Exception: self.has_uncertain_outcome = True; raise
        if str(getattr(report, "status", "") or "").strip().lower() in _ACCEPTED: self.submitted_count += 1
        elif not _is_definitive_unsubmitted(report): self.has_uncertain_outcome = True
        return report


    def __getattr__(self, item: str) -> Any:
        return getattr(self._inner, item)


def _is_http(exc: BaseException, code: int) -> bool:
    name = {404: "NotFound", 412: "PreconditionFailed"}.get(code)
    if name is None:
        return False
    if not any(cls.__name__ == name for cls in type(exc).__mro__):
        return False
    err_code, response = getattr(exc, "code", None), getattr(exc, "response", None)
    if callable(err_code):
        err_code = err_code()
    resp_code = getattr(response, "status_code", None)
    return (err_code is None or err_code == code) and (resp_code is None or resp_code == code)


def _scaling_to_bytes(s: CapitalScalingState, signal_date: str, updated_at: str) -> bytes:
    payload = {"schema_version": _SCALING_SCHEMA, "peak_index": s.peak_index, "dd_lock": s.dd_lock, "dd_act": s.dd_act,
               "lambda_index": s.lambda_index, "hold": s.hold, "signal_date": signal_date, "updated_at": updated_at}
    return json.dumps(payload, sort_keys=True, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _scaling_from_bytes(body: object) -> tuple[CapitalScalingState, str]:
    if not isinstance(body, (bytes, bytearray)): raise V2StateStoreError("v2_state_corrupt")
    try:
        d = json.loads(bytes(body).decode("utf-8")); sig_date = d.get("signal_date")
        if not isinstance(d, dict) or d.get("schema_version") != _SCALING_SCHEMA or not _valid_date(sig_date):
            raise ValueError("bad schema")
        return CapitalScalingState(peak_index=d["peak_index"], dd_lock=d["dd_lock"], dd_act=d["dd_act"], lambda_index=d["lambda_index"], hold=d["hold"]), sig_date
    except Exception: raise V2StateStoreError("v2_state_corrupt") from None


def _gcs_scaling_blob(store: Any) -> Any | None:
    if hasattr(store, "_bucket") or isinstance(store, GcsV2HwmStateStore):
        if not (hasattr(store, "_bucket") and hasattr(store, "_object_name")):
            raise V2StateStoreError("v2_state_store_unavailable")
        return store._bucket.blob(f"{store._object_name}.scaling.json")
    return None


def _probe_scaling_state(state_store: Any, scaling_store: Any) -> tuple[CapitalScalingState | None, int, str | None, bool]:
    if scaling_store is not None:
        try:
            loaded, gen = scaling_store.load()
        except V2StateStoreError as exc:
            if exc.reason_code == "v2_state_not_found":
                return None, 0, None, True
            raise
        if isinstance(gen, bool) or not isinstance(gen, int) or gen < 0:
            raise V2StateStoreError("v2_state_store_unavailable")
        if loaded is None:
            return None, gen, None, True
        scaling_state = getattr(loaded, "state", None)
        sig_date = getattr(loaded, "signal_date", None)
        if not isinstance(scaling_state, CapitalScalingState) or not _valid_date(sig_date):
            raise V2StateStoreError("v2_state_corrupt")
        return scaling_state, gen, sig_date, True
    blob = _gcs_scaling_blob(state_store)
    if blob is not None:
        try:
            blob.reload()
            raw_gen = getattr(blob, "generation", None)
            if isinstance(raw_gen, bool) or not isinstance(raw_gen, int) or raw_gen < 0:
                raise V2StateStoreError("v2_state_store_unavailable")
            state, sig_date = _scaling_from_bytes(blob.download_as_bytes(if_generation_match=raw_gen))
            return state, raw_gen, sig_date, True
        except V2StateStoreError:
            raise
        except Exception as exc:
            if _is_http(exc, 404):
                return None, 0, None, True
            raise V2StateStoreError("v2_state_store_unavailable") from None
    return None, 0, None, False


def _load_scaling_state(
    state_store: Any,
    persisted: V2PersistedState,
    explicit: CapitalScalingState | None,
    scaling_store: Any,
    *,
    require_durable: bool = False,
) -> tuple[CapitalScalingState | None, int]:
    loaded, gen, sig_date, is_durable = _probe_scaling_state(state_store, scaling_store)
    if (require_durable or persisted.last_signal_date is not None) and not is_durable:
        raise V2StateStoreError("v2_state_store_unavailable")
    if loaded is not None:
        if sig_date != persisted.last_signal_date:
            raise V2StateStoreError("v2_state_corrupt")
        if explicit is not None and explicit != loaded:
            raise V2StateStoreError("v2_state_config_invalid")
        return loaded, gen
    if explicit is not None:
        return explicit, gen
    if persisted.last_signal_date is not None:
        raise V2StateStoreError("v2_state_not_found")
    return None, 0


def _save_scaling_state(
    state_store: Any, scaling_state: CapitalScalingState, *, gen: int, signal_date: str, updated_at: str, scaling_store: Any
) -> None:
    if scaling_store is not None:
        scaling_store.save_optimistic(
            V2PersistedScalingState(state=scaling_state, signal_date=signal_date, updated_at=updated_at),
            if_generation_match=gen,
        )
        return
    blob = _gcs_scaling_blob(state_store)
    if blob is None:
        raise V2StateStoreError("v2_state_store_unavailable")
    try:
        blob.upload_from_string(_scaling_to_bytes(scaling_state, signal_date, updated_at), if_generation_match=gen)
    except Exception as exc:
        raise V2StateStoreError("v2_state_concurrency_conflict" if _is_http(exc, 412) else "v2_state_store_unavailable") from None


@dataclass(frozen=True)
class AutonomousV2CycleConfig:
    """Validated opt-in configuration for one autonomous V2 paper cycle."""
    service_name: str; account_id: str; signal_date: str; frozen_paper_nav_usd: float
    risk_tier: str = "BALANCED_COMPOUNDING"; dry_run_only: bool = True; allow_bootstrap: bool = False
    max_half_spread_bps: float = 25.0; order_type: str = "market"

    def __post_init__(self) -> None:
        errors = self.validation_errors()
        if errors: raise ValueError("AUTONOMOUS_V2_CONFIG_INVALID: " + ", ".join(dict.fromkeys(errors)))

    def validation_errors(self) -> list[str]:
        checks = {
            "PAPER_ACCOUNT_MUST_BE_DU_SIMULATED": not (isinstance(self.account_id, str) and _PAPER_ACCOUNT_RE.fullmatch(self.account_id)),
            "INVALID_SIGNAL_DATE": not _valid_date(self.signal_date),
            "INVALID_FROZEN_PAPER_NAV_USD": not _is_positive_finite_number(self.frozen_paper_nav_usd),
            "UNSUPPORTED_RISK_TIER": not (isinstance(self.risk_tier, str) and self.risk_tier in _TIERS),
            "INVALID_DRY_RUN_ONLY_FLAG": not isinstance(self.dry_run_only, bool),
            "INVALID_ALLOW_BOOTSTRAP_FLAG": not isinstance(self.allow_bootstrap, bool),
            "INVALID_MAX_HALF_SPREAD_BPS": not _is_positive_finite_number(self.max_half_spread_bps),
            "INVALID_ORDER_TYPE": not (isinstance(self.order_type, str) and _order_type(self.order_type) in {"market", "limit"}),
        }
        return [*_service_name_errors(self.service_name), *(code for code, bad in checks.items() if bad)]

    @property
    def safety_invariants(self) -> dict[str, Any]:
        return {"live_enabled": False, "pilot_live_enabled": False, "kelly_enabled": False, "stop_loss_return_enabled": False,
                "external_reserve_h_usd": 0.0, "whole_share_only": True, "margin_enabled": False, "options_enabled": False, "futures_enabled": False}

    def to_service_config(self) -> V2PaperServiceConfig:
        return V2PaperServiceConfig(
            service_name=self.service_name, account_id=self.account_id, frozen_paper_nav_usd=self.frozen_paper_nav_usd,
            risk_tier=self.risk_tier, allow_growth_risk_tier=self.risk_tier == "GROWTH_COMPOUNDING",
            max_half_spread_bps=self.max_half_spread_bps, dry_run_only=self.dry_run_only,
            paper_enabled=not self.dry_run_only, **self.safety_invariants,
        )


@dataclass(frozen=True)
class AutonomousV2CycleResult:
    """Sanitized outcome of one autonomous V2 paper cycle."""
    status: str; ok: bool; orders_placed: int; signal_date: str; risk_tier: str; dry_run_only: bool
    plan: V2PaperCyclePlan | None = None; execution: V2PaperCycleExecutionResult | None = None
    claim: V2CycleClaim | None = None; claim_outcome: str | None = None; recovery_receipt: Mapping[str, Any] | None = None
    reason_code: str | None = None; preview_intents: tuple[Mapping[str, Any], ...] = ()
    state_persisted: bool = False; claim_completed: bool = False

    def as_dict(self) -> dict[str, Any]:
        names = ("status", "ok", "orders_placed", "signal_date", "risk_tier", "dry_run_only",
                 "claim_outcome", "reason_code", "state_persisted", "claim_completed")
        return {**{n: getattr(self, n) for n in names}, "preview_intents": [dict(i) for i in self.preview_intents],
                "recovery_receipt": dict(self.recovery_receipt) if self.recovery_receipt else None}


def _outcome(
    config: AutonomousV2CycleConfig, status: str, ok: bool, *, plan: V2PaperCyclePlan | None = None,
    execution: V2PaperCycleExecutionResult | None = None, claim: V2CycleClaim | None = None,
    claim_outcome: str | None = None, receipt: Mapping[str, Any] | None = None, reason: str | None = None,
    orders: int = 0, state: bool = False, done: bool = False,
) -> AutonomousV2CycleResult:
    return AutonomousV2CycleResult(
        status, ok, orders, config.signal_date, config.risk_tier, config.dry_run_only,
        plan, _sanitize_execution(execution), claim, claim_outcome, receipt, reason, _preview(plan), state, done,
    )


def _recovery_result(
    config: AutonomousV2CycleConfig, plan: V2PaperCyclePlan | None, claim: V2CycleClaim, inspector: Callable[[], object] | None
) -> AutonomousV2CycleResult:
    try:
        if inspector is None: raise ValueError("missing recovery inspector")
        insp = inspector()
        receipt = build_interrupt_recovery_receipt(
            claim=claim, broker_open_orders=_field(insp, "broker_open_orders"), broker_executions=_field(insp, "broker_executions"),  # type: ignore[arg-type]
            broker_positions=_field(insp, "broker_positions"), settled_cash_usd=_field(insp, "settled_cash_usd"),  # type: ignore[arg-type]
        )
        return _outcome(config, "recovery_required", False, plan=plan, claim=claim, claim_outcome="recovery_required", receipt=receipt)
    except Exception:
        return _outcome(config, "recovery_required", False, plan=plan, claim=claim, claim_outcome="recovery_required", reason="recovery_inspection_failed")


def _try_existing_in_flight(
    config: AutonomousV2CycleConfig, plan: V2PaperCyclePlan, claim_store: Any, inspector: Callable[[], object] | None
) -> AutonomousV2CycleResult | None:
    if claim_store is None or not hasattr(claim_store, "load_claim"): return None
    try: existing, _ = claim_store.load_claim(config.signal_date)
    except V2StateStoreError as exc:
        return None if exc.reason_code == "v2_state_not_found" else _outcome(config, "blocked", False, plan=plan, reason=exc.reason_code)
    except Exception:
        return _outcome(config, "blocked", False, plan=plan, reason="claim_store_unavailable")
    return _recovery_result(config, plan, existing, inspector) if existing.status == "in_flight" else None


def _freeze_inputs(market: object, broker: object) -> dict[str, Any]:
    raw_monthly, raw_prices = _field(market, "monthly_total_returns"), _field(market, "prices_usd")
    raw_shares, working = _field(broker, "current_shares"), _field(broker, "has_working_orders")
    if not isinstance(raw_monthly, Mapping) or not isinstance(raw_prices, Mapping) or not isinstance(raw_shares, Mapping) or not isinstance(working, bool):
        raise ValueError("invalid provider types")
    return {
        "monthly": {str(k): tuple(v) for k, v in raw_monthly.items()}, "spy": tuple(_field(market, "spy_daily_closes")),  # type: ignore[arg-type]
        "prices": dict(raw_prices), "quotes": _quotes(_field(market, "quotes", None)),
        "ending": _field(broker, "ending_equity_usd"), "cash": _field(broker, "settled_cash_usd"),
        "shares": dict(raw_shares), "snapshot": _field(broker, "position_snapshot"), "working": working,
    }


def _persisted_hwm_update(persisted: V2PersistedState, result: V2PaperCycleExecutionResult, signal_date: str, stamp: str) -> V2PersistedState:
    nxt = result.plan.hwm_update.next_state  # type: ignore[union-attr]
    return V2PersistedState(
        equity_usd=nxt.equity_usd, governed_hwm_usd=nxt.governed_hwm_usd, cumulative_net_deposits_usd=persisted.cumulative_net_deposits_usd,
        external_reserve_h_usd=0.0, underwater_sessions=nxt.underwater_sessions, twr_index=nxt.twr_index, twr_peak_index=nxt.twr_peak_index,
        bankroll_twr_index=nxt.bankroll_twr_index, bankroll_twr_peak_index=nxt.bankroll_twr_peak_index,
        prior_regime_risk_on=getattr(getattr(result.plan.portfolio_target, "bucket_a", None), "regime_risk_on", persisted.prior_regime_risk_on),
        last_signal_date=signal_date, updated_at=stamp,
    )


def run_autonomous_v2_cycle(  # noqa: C901 - lifecycle order is the contract
    config: AutonomousV2CycleConfig,
    state_store: GcsV2HwmStateStore | None = None,
    claim_store: GcsV2CycleClaimStore | None = None,
    market_data_loader: Callable[[], object] | None = None,
    broker_state_loader: Callable[[], object] | None = None,
    broker_recovery_inspector: Callable[[], object] | None = None,
    halt_marker_loader: Callable[[], object] | None = None,
    heartbeat_loader: Callable[[], Sequence[object]] | None = None,
    delegate: ExecutionPort | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    *,
    owner_confirmed: bool = False,
    prior_scaling_state: CapitalScalingState | None = None,
    scaling_state_store: Any | None = None,
) -> AutonomousV2CycleResult:
    """Run one crash-safe V2 paper cycle with the frozen safety invariants."""
    if not isinstance(config, AutonomousV2CycleConfig) or state_store is None or not isinstance(owner_confirmed, bool):
        raise ValueError("AUTONOMOUS_V2_CONFIG_INVALID")
    if market_data_loader is None or broker_state_loader is None:
        return _outcome(config, "blocked", False, reason="missing_provider_loader")

    try:
        persisted, generation = state_store.load_or_bootstrap(frozen_nav_usd=config.frozen_paper_nav_usd, allow_bootstrap=config.allow_bootstrap)
        loaded_scaling, scaling_gen = _load_scaling_state(
            state_store, persisted, prior_scaling_state, scaling_state_store, require_durable=not config.dry_run_only
        )
    except Exception as exc:
        return _outcome(config, "blocked", False, reason=exc.reason_code if isinstance(exc, V2StateStoreError) else "v2_state_store_unavailable")

    try: frozen = _freeze_inputs(market_data_loader(), broker_state_loader())
    except Exception: return _outcome(config, "blocked", False, reason="provider_inputs_unavailable")

    try:
        spec = _planning_spec(config.risk_tier, require_frozen=not config.dry_run_only)
        cycle_inputs = dict(
            config=config.to_service_config(), prior_hwm_state=_hwm_state(persisted), prior_scaling_state=loaded_scaling,
            prior_net_deposits_usd=persisted.cumulative_net_deposits_usd, ending_equity_usd=frozen["ending"],
            settled_cash_usd=frozen["cash"], monthly_total_returns=frozen["monthly"], spy_daily_closes=frozen["spy"],
            prior_regime_risk_on=persisted.prior_regime_risk_on, prices_usd=frozen["prices"],
            current_shares=frozen["shares"], quotes=frozen["quotes"], owner_confirmed=owner_confirmed,
        )
        plan = plan_v2_paper_cycle(**cycle_inputs, spec=spec, order_type=_order_type(config.order_type), require_frozen_spec=not config.dry_run_only)  # type: ignore[arg-type]
    except Exception:
        return _outcome(config, "blocked", False, reason="planning_failed")
    if plan.risk_tier != config.risk_tier:
        return _outcome(config, "blocked", False, reason="risk_tier_mismatch")

    if config.dry_run_only:
        return _outcome(config, "dry_run_ok" if plan.ok else "blocked", plan.ok, plan=plan, reason=None if plan.ok else (plan.fail_closed_reasons[0] if plan.fail_closed_reasons else "plan_not_ok"))

    if frozen["working"] or not plan.ok:
        recovered = _try_existing_in_flight(config, plan, claim_store, broker_recovery_inspector)
        if recovered is not None: return recovered
        reason = "working_orders_present" if frozen["working"] else (plan.fail_closed_reasons[0] if plan.fail_closed_reasons else "plan_not_ok")
        return _outcome(config, "blocked", False, plan=plan, reason=reason)

    missing_reason = "missing_claim_store" if claim_store is None else ("MISSING_EXECUTION_PORT" if delegate is None else ("missing_execution_dependency" if halt_marker_loader is None or heartbeat_loader is None else None))
    if missing_reason is not None: return _outcome(config, "blocked", False, plan=plan, reason=missing_reason)

    try:
        acquired = claim_store.acquire_claim(config.signal_date, intent_digest=compute_intents_digest(_preview(plan)), planned_orders_count=len(plan.order_intents), now=now)
    except Exception as exc:
        return _outcome(config, "blocked", False, plan=plan, reason=exc.reason_code if isinstance(exc, V2StateStoreError) else "claim_store_unavailable")

    if acquired.outcome == "already_completed": return _outcome(config, "already_completed", True, plan=plan, claim=acquired.claim, claim_outcome="already_completed")
    if acquired.outcome == "recovery_required": return _recovery_result(config, plan, acquired.claim, broker_recovery_inspector)
    if acquired.outcome != "acquired": return _outcome(config, "blocked", False, plan=plan, reason="claim_outcome_invalid")

    tracker = _TrackingExecutionPort(delegate)  # type: ignore[arg-type]
    try:
        result = execute_v2_paper_cycle(
            **cycle_inputs, spec=spec, order_type=_order_type(config.order_type), delegate=tracker,  # type: ignore[arg-type]
            load_halt_marker=halt_marker_loader, load_heartbeat_observations=heartbeat_loader,
            load_paper_positions=lambda: frozen["snapshot"], calendar_name="NYSE", timezone_name="America/New_York", now=now,
        )
    except Exception:
        return _outcome(config, "execution_incomplete", False, orders=tracker.submitted_count, plan=plan, claim=acquired.claim, claim_outcome="acquired", reason="execution_failed")
    if result.plan is None or result.plan.risk_tier != config.risk_tier:
        return _outcome(
            config, "execution_incomplete", False, orders=max(result.orders_placed, tracker.submitted_count),
            plan=result.plan, execution=result, claim=acquired.claim, claim_outcome="acquired", reason="risk_tier_mismatch",
        )

    if not result.ok or tracker.has_uncertain_outcome:
        total_orders = max(result.orders_placed, tracker.submitted_count)
        uncertain = total_orders > 0 or tracker.has_uncertain_outcome or any(not _is_definitive_unsubmitted(r) for r in result.rejected_reports)
        reason = "uncertain_execution_outcome" if (result.ok and tracker.has_uncertain_outcome) else _execution_reason(result)
        return _outcome(config, "execution_incomplete" if uncertain else "blocked", False, orders=total_orders, plan=result.plan, execution=result, claim=acquired.claim, claim_outcome="acquired", reason=reason)
    if result.plan.hwm_update is None or result.plan.scaling_decision is None:
        return _outcome(config, "execution_incomplete", False, orders=result.orders_placed, plan=result.plan, execution=result, claim=acquired.claim, claim_outcome="acquired", reason="missing_hwm_update")

    try:
        stamp = _stamp(now)
        _save_scaling_state(state_store, result.plan.scaling_decision.state, gen=scaling_gen, signal_date=config.signal_date, updated_at=stamp, scaling_store=scaling_state_store)
        state_store.save_optimistic(_persisted_hwm_update(persisted, result, config.signal_date, stamp), if_generation_match=generation)
    except Exception as exc:
        return _outcome(config, "execution_incomplete", False, orders=result.orders_placed, plan=result.plan, execution=result, claim=acquired.claim, claim_outcome="acquired", reason=exc.reason_code if isinstance(exc, V2StateStoreError) else "state_persist_failed")

    try:
        completed_claim, _ = claim_store.mark_completed(acquired.claim, generation=acquired.generation, orders_placed=result.orders_placed, now=now)
    except Exception as exc:
        return _outcome(config, "execution_incomplete", False, orders=result.orders_placed, plan=result.plan, execution=result, claim=acquired.claim, claim_outcome="acquired", reason=exc.reason_code if isinstance(exc, V2StateStoreError) else "claim_completion_failed", state=True)

    return _outcome(config, "completed", True, orders=result.orders_placed, plan=result.plan, execution=result, claim=completed_claim, claim_outcome="acquired", state=True, done=True)
