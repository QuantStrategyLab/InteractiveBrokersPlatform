"""PAPER-only scheduler entry point. The runtime is supplied by trusted wiring."""

from datetime import date

from ..application.v2_pilot_live_factory import PilotRuntime, build_pilot_cycle
from ..application.v2_pilot_rehearsal import PaperApproval, PilotCycleReceipt, PilotCycleResult, PilotRehearsalRuntime


def run_pilot_rehearsal(
    *, signal_date: date, runtime: PilotRuntime | PilotRehearsalRuntime,
) -> PilotCycleReceipt:
    if type(signal_date) is not date:
        raise ValueError("INVALID_SIGNAL_DATE")

    if isinstance(runtime, PilotRuntime):
        approval = runtime.paper_approval
        if not isinstance(approval, PaperApproval):
            if runtime.guard.mode != "paper":
                raise ValueError("PILOT_PAPER_REQUIRED")
            return PilotCycleReceipt("blocked", ("PILOT_APPROVAL_INVALID",), None, signal_date,
                                     runtime.approval_id, "", runtime.risk_tier, "", None)
        limits = approval.limits
        try:
            if runtime.guard.mode != "paper" or runtime.live_namespace is None:
                raise ValueError("PILOT_PAPER_REQUIRED")
            runtime = PilotRehearsalRuntime(runtime.guard, approval, runtime.live_namespace, build_pilot_cycle(runtime))
        except Exception:
            return PilotCycleReceipt("blocked", ("PILOT_FACTS_INCOMPLETE",), None, signal_date, limits.approval_id,
                                     limits.strategy_version, limits.risk_tier, limits.calendar_version, None)

    limits = runtime.approval.limits
    try:
        reasons = runtime.paper_errors()
    except Exception:
        reasons = ("PILOT_FACTS_INCOMPLETE",)

    if reasons:
        result = PilotCycleResult("blocked", reasons, None)
    else:
        try:
            result = runtime.strict_cycle.run(
                signal_date=signal_date, approval=runtime.approval, guard=runtime.guard,
            )
        except Exception:
            # Execution may have reached the broker. Never infer a zero write count.
            result = PilotCycleResult("unknown", ("PILOT_RECONCILIATION_REQUIRED",), None)

    return PilotCycleReceipt(
        result.status, result.reasons, result.evidence, signal_date, limits.approval_id,
        limits.strategy_version, limits.risk_tier, limits.calendar_version, runtime.rehearsal,
    )
