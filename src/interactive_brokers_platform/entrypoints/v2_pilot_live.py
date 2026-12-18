"""Dedicated scheduler entry point. No HTTP or request-selectable mode."""

from datetime import date

from quant_platform_kit.common._account_run_lease import Lease

from ..application.v2_pilot_run_lease import run_with_lease
from ..application.v2_pilot_live_factory import PilotRuntime, build_pilot_cycle
from ..application.v2_pilot_rehearsal import PilotCycleReceipt
from ..application.v2_pilot_trade_evidence import TradeEvidence


def run_pilot_live(*, signal_date: date, runtime: PilotRuntime, call_id: str | None = None) -> PilotCycleReceipt:
    if type(signal_date) is not date:
        raise ValueError("INVALID_SIGNAL_DATE")
    if runtime.guard.mode != "pilot_live":
        raise ValueError("PILOT_LIVE_REQUIRED")
    trade = TradeEvidence.start(runtime, call_id)
    return run_with_lease(runtime, signal_date, "run_pilot_live",
                          lambda lease: _live(signal_date, runtime, lease, trade), trade)


def _live(signal_date: date, runtime: PilotRuntime, lease: Lease, trade: TradeEvidence) -> PilotCycleReceipt:
    cycle = build_pilot_cycle(runtime, run_lease=lease, trade=trade)
    limits = cycle.limits
    result = cycle.execute(signal_date)
    return PilotCycleReceipt(
        result.status, result.reasons, result.evidence, signal_date, limits.approval_id,
        limits.strategy_version, limits.risk_tier, limits.calendar_version, None,
    )
