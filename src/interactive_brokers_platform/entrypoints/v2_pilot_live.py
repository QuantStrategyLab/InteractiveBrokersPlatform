"""Dedicated scheduler entry point. No HTTP or request-selectable mode."""

from datetime import date

from ..application.v2_pilot_live_factory import PilotRuntime, build_pilot_cycle
from ..application.v2_pilot_rehearsal import PilotCycleReceipt


def run_pilot_live(*, signal_date: date, runtime: PilotRuntime) -> PilotCycleReceipt:
    if type(signal_date) is not date:
        raise ValueError("INVALID_SIGNAL_DATE")
    if runtime.guard.mode != "pilot_live":
        raise ValueError("PILOT_LIVE_REQUIRED")
    cycle = build_pilot_cycle(runtime)
    limits = cycle.limits
    result = cycle.execute(signal_date)
    return PilotCycleReceipt(
        result.status, result.reasons, result.evidence, signal_date, limits.approval_id,
        limits.strategy_version, limits.risk_tier, limits.calendar_version, None,
    )
