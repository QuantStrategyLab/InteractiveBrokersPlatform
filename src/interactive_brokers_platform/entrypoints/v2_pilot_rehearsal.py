"""PAPER-only scheduler entry point. The runtime is supplied by trusted wiring."""

from datetime import date

from ..application.v2_pilot_rehearsal import PilotCycleReceipt, PilotCycleResult, PilotRehearsalRuntime


def run_pilot_rehearsal(
    *, signal_date: date, runtime: PilotRehearsalRuntime,
) -> PilotCycleReceipt:
    if type(signal_date) is not date:
        raise ValueError("INVALID_SIGNAL_DATE")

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
