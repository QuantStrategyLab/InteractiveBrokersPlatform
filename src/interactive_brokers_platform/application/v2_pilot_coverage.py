"""Account-scoped evidence for the interval between Activity Flex and Gateway."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from typing import TYPE_CHECKING

from .v2_pilot_baseline import REVIEW, require
from .v2_pilot_facts import _ET

if TYPE_CHECKING:
    from .v2_pilot_runtime import PilotRuntime


@dataclass(frozen=True, repr=False)
class TradeConfirmations:
    """A complete Flex trade-confirmation interval, including an explicit empty result."""

    account_id: str
    coverage_start: datetime
    coverage_end: datetime
    rows: tuple[object, ...]


def coverage_start(r: PilotRuntime, cutoff: datetime, now: datetime) -> datetime:
    """Return the start of proven Gateway history. Confirm the uncovered gap separately."""
    midnight = datetime.combine(now.astimezone(_ET).date(), time.min, _ET)
    start = midnight
    if r.gateway_connected_since is not None:
        connected = r.gateway_connected_since()
        require(connected.utcoffset() is not None and connected <= now)
        start = min(connected, midnight)
    if cutoff < start:
        if r.read_trade_confirmations is None:
            raise ValueError(REVIEW)
        gap = r.read_trade_confirmations(cutoff, start)
        require(isinstance(gap, TradeConfirmations) and gap.account_id == r.namespace.account_id)
        require(gap.coverage_start <= cutoff and gap.coverage_end >= start and gap.rows == ())
    return start
