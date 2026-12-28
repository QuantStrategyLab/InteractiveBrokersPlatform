"""In-memory facts for one protected pilot receipt, including incomplete cycles."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date
from hashlib import sha256
from typing import TYPE_CHECKING
from uuid import uuid4

from quant_platform_kit.common.runtime_control_client import PilotControlPermit
from quant_platform_kit.risk.fuse_readback_store import load_pilot_fuse_readback
from quant_platform_kit.risk.pilot_execution_limits import LimitDecision, PilotExecutionLimits

from .v2_pilot_config import DELAYED, DELAY_SECONDS
from .v2_pilot_rehearsal import (
    PilotCheck, PilotChecks, PilotCycleEvidence, PilotCycleResult, PilotDecision, PilotOrderResult, PilotReconciliation,
    PilotSettlement, public_reason,
)

if TYPE_CHECKING:
    from .v2_pilot_live_factory import _SettlementCycle
    from .v2_pilot_runtime import PilotRuntime


def check(value, limit, passed: bool) -> PilotCheck:
    return PilotCheck(str(value), str(limit), "passed" if passed else "failed")


def exposure_checks(checks: PilotChecks, decision: LimitDecision, limits: PilotExecutionLimits) -> None:
    # QPK computes both numbers before reconciliation, then checks the order before turnover.
    bound, turnover = decision.notional_bound, decision.projected_turnover_usd
    if turnover is None or "PILOT_RECONCILIATION_REQUIRED" in decision.reasons:
        return
    order_ok = "PILOT_ORDER_LIMIT" not in decision.reasons
    checks.order_notional_usd = check(bound, limits.max_order_notional_usd, order_ok)
    if order_ok:
        checks.daily_turnover_usd = check(
            turnover, limits.max_daily_turnover_usd, "PILOT_DAILY_TURNOVER_LIMIT" not in decision.reasons,
        )
    else:
        checks.daily_turnover_usd = PilotCheck(str(turnover), str(limits.max_daily_turnover_usd))


def revisions(checks: PilotChecks, permit: PilotControlPermit) -> None:
    checks.control_revision = permit.revision
    checks.risk_revision = permit.risk_revision
    checks.stop_revision = permit.stop_revision


def read_fuse(cycle: _SettlementCycle):
    """Keep QPK's original source and continuity state. Hash only the bytes it consumes."""
    r = cycle.r
    source = r.fuse
    reader = source.gcs_reader

    def measured(bucket, obj):
        data = reader(bucket, obj)
        if isinstance(data, bytes):
            cycle.trade.checks.fuse_sha256 = sha256(data).hexdigest()
        return data

    source.gcs_reader = measured
    try:
        return load_pilot_fuse_readback(source=source, expected_binding=r.binding, trade_date=cycle.day, now=r.now(),
                                        allow_reductions=bool(cycle.limits.lower_limits or cycle.limits.books))
    finally:
        source.gcs_reader = reader


def _state(value: int | None, missing: str = "unknown") -> str:
    if value is None:
        return missing
    return "measured" if value else "measured_zero"


@dataclass
class _DelayedDecision(PilotDecision):
    """Include the approved quote policy even when capture fails before a sample."""

    quote_source: str = DELAYED
    market_data_type: int = 3
    delay_seconds: int = DELAY_SECONDS


@dataclass
class TradeEvidence:
    decision: PilotDecision
    day: date | None = None
    intent_id: str | None = None
    planned: int | None = None
    reserved: int | None = 0
    smoke: bool = False
    place_calls: int = 0
    cancel_calls: int = 0
    unresolved: int | None = None
    pending_checked: bool = False
    hold_lease: bool = False
    observation_pending: bool = False
    orders: list[PilotOrderResult] = field(default_factory=list)
    reconciliation: PilotReconciliation = field(default_factory=PilotReconciliation)
    settlements: list[PilotSettlement] = field(default_factory=list)
    close_proofs: list[tuple[date, str]] = field(default_factory=list)

    @classmethod
    def start(cls, runtime: PilotRuntime, call_id: str | None = None) -> TradeEvidence:
        decision = _DelayedDecision if runtime.quote_source == DELAYED else PilotDecision
        return cls(decision(call_id or uuid4().hex, runtime.approval_id, runtime.approval_pins))

    @property
    def checks(self) -> PilotChecks:
        return self.decision.final or self.decision.pre_trade

    def blocked(self, reasons: tuple[str, ...]) -> PilotCycleResult:
        return PilotCycleResult("blocked", reasons, self.evidence(reasons, interrupted=True))

    def injected_evidence(self, result: PilotCycleResult) -> PilotCycleEvidence:
        evidence = result.evidence
        if evidence is None:
            return self.evidence(result.reasons, unobserved=True)
        if result.status == "unknown":
            _mark_unknown(self.decision.pre_trade)
        counts = dict(
            planned=_state(evidence.planned), reserved=_state(evidence.reserved),
            submitted=_state(evidence.submitted), cancelled=_state(evidence.cancel_calls),
            rejected=_state(evidence.rejected), unresolved=_state(evidence.unresolved),
        )
        return replace(evidence, place_calls=evidence.submitted, decision=self.decision, count_states=counts,
                       alerts=tuple(public_reason(reason) for reason in evidence.alerts))

    def evidence(self, alerts: tuple[str, ...] = (), *, interrupted=False, unobserved=False) -> PilotCycleEvidence:
        missing = "unknown" if interrupted or unobserved else "not_checked"
        if missing == "unknown":
            for checks in (self.decision.pre_trade, self.decision.final):
                if checks is not None:
                    _mark_unknown(checks)
        # An injected rehearsal can fail without exposing its broker boundaries.
        places = None if unobserved else self.place_calls
        cancels = None if unobserved else self.cancel_calls
        reserved = None if unobserved else self.reserved
        rejected = _rejected(self.decision, unobserved)
        counts = dict(
            planned=_state(self.planned, missing),
            reserved=_state(reserved), submitted=_state(places), cancelled=_state(cancels),
            rejected=_state(rejected),
            unresolved=_state(self.unresolved, "unknown" if self.pending_checked else missing),
        )
        return PilotCycleEvidence(
            self.intent_id, self.day, self.planned, reserved, places, rejected, None, None, None, None, None,
            tuple(self.orders), self.unresolved, self.reconciliation, tuple(public_reason(reason) for reason in alerts),
            smoke=self.smoke, place_calls=places, cancel_calls=cancels, count_states=counts, decision=self.decision,
            settlements=tuple(self.settlements), close_proofs=tuple(self.close_proofs),
        )


def _mark_unknown(checks: PilotChecks) -> None:
    for name, item in vars(checks).items():
        if isinstance(item, PilotCheck) and item.result == "not_checked":
            setattr(checks, name, replace(item, result="unknown"))


def _rejected(decision: PilotDecision, unobserved: bool) -> int | None:
    if unobserved or (decision.attempt_id is not None and decision.outcome in (None, "Unknown")):
        return None
    return int(decision.outcome == "Rejected")


def full_evidence(cycle: _SettlementCycle, alerts: tuple[str, ...], *, interrupted=False) -> PilotCycleEvidence:
    facts, offset = cycle.current.risk, cycle.market.clock_offset
    checked = cycle.checked_at
    trade = cycle.trade
    trade.unresolved = len(cycle.risk.read_state().pending)
    return replace(
        trade.evidence((*alerts, *cycle.child_alerts), interrupted=interrupted),
        facts_from=facts.continuous_since, facts_through=facts.account.observed_at,
        quote_age_seconds=max((checked - q.as_of).total_seconds() for q in cycle.market.quotes.values()) if checked else None,
        clock_skew_seconds=offset.total_seconds() if offset is not None else None,
        fuse_as_of=cycle.fuse.generated_at if checked else None,
    )
