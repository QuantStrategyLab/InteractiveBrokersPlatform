"""PAPER-only scheduler entry point. The runtime is supplied by trusted wiring."""

from dataclasses import replace
from datetime import date
from uuid import uuid4

from quant_platform_kit.common._account_run_lease import Lease

from ..application.v2_pilot_run_lease import run_with_lease
from ..application.v2_pilot_live_factory import PilotRuntime, build_pilot_cycle
from ..application.v2_pilot_rehearsal import (
    PaperApproval, PilotCycleReceipt, PilotCycleResult, PilotDecision, PilotRehearsalRuntime,
)
from ..application.v2_pilot_trade_evidence import TradeEvidence


def run_pilot_rehearsal(
    *, signal_date: date, runtime: PilotRuntime | PilotRehearsalRuntime, call_id: str | None = None,
) -> PilotCycleReceipt:
    if type(signal_date) is not date:
        raise ValueError("INVALID_SIGNAL_DATE")

    if isinstance(runtime, PilotRuntime):
        trade = TradeEvidence.start(runtime, call_id)
        approval = runtime.paper_approval
        if not isinstance(approval, PaperApproval):
            if runtime.guard.mode != "paper":
                raise ValueError("PILOT_PAPER_REQUIRED")
            reasons = ("PILOT_APPROVAL_INVALID",)
            return PilotCycleReceipt("blocked", reasons, trade.evidence(reasons), signal_date,
                                     runtime.approval_id, "", runtime.risk_tier, "", None)
        return run_with_lease(
            runtime, signal_date, "run_pilot_rehearsal",
            lambda lease: _paper(signal_date, runtime, approval, lease, trade), trade,
        )
    trade = TradeEvidence(PilotDecision(call_id or uuid4().hex, runtime.approval.limits.approval_id))
    return _rehearse(signal_date, runtime, trade, injected=True)


def _paper(
    signal_date: date, runtime: PilotRuntime, approval: PaperApproval, lease: Lease, trade: TradeEvidence,
) -> PilotCycleReceipt:
    limits = approval.limits
    try:
        if runtime.guard.mode != "paper" or runtime.live_namespace is None:
            raise ValueError("PILOT_PAPER_REQUIRED")
        cycle = build_pilot_cycle(runtime, run_lease=lease, trade=trade)
        rehearsal = PilotRehearsalRuntime(runtime.guard, approval, runtime.live_namespace, cycle)
    except Exception:
        reasons = ("PILOT_FACTS_INCOMPLETE",)
        return PilotCycleReceipt("blocked", reasons, trade.evidence(reasons, interrupted=True), signal_date,
                                 limits.approval_id, limits.strategy_version, limits.risk_tier, limits.calendar_version, None)
    return _rehearse(signal_date, rehearsal, trade)


def _rehearse(
    signal_date: date, runtime: PilotRehearsalRuntime, trade: TradeEvidence, *, injected=False,
) -> PilotCycleReceipt:
    limits = runtime.approval.limits
    interrupted = False
    try:
        reasons = runtime.paper_errors()
    except Exception:
        reasons = ("PILOT_FACTS_INCOMPLETE",)
        interrupted = True

    if reasons:
        result = PilotCycleResult("blocked", reasons, trade.evidence(reasons, interrupted=interrupted))
    else:
        try:
            result = runtime.strict_cycle.run(
                signal_date=signal_date, approval=runtime.approval, guard=runtime.guard,
            )
        except Exception:
            reasons = ("PILOT_RECONCILIATION_REQUIRED",)
            result = PilotCycleResult("unknown", reasons, trade.evidence(reasons, interrupted=True, unobserved=injected))
        else:
            if injected:
                result = replace(result, evidence=trade.injected_evidence(result))

    if limits.books and not injected:
        limits = runtime.strict_cycle.limits
    return PilotCycleReceipt(
        result.status, result.reasons, result.evidence, signal_date, limits.approval_id,
        limits.strategy_version, limits.risk_tier, limits.calendar_version, runtime.rehearsal,
    )
