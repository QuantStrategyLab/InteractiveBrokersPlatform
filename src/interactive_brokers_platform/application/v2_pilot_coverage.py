"""Account-scoped evidence for the interval between Activity Flex and Gateway."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import TYPE_CHECKING

from .v2_pilot_baseline import REVIEW, require
from .v2_pilot_facts import _ET

if TYPE_CHECKING:
    from .v2_pilot_runtime import PilotRuntime


@dataclass(frozen=True, repr=False)
class TradeConfirmation:
    execution_id: str
    account_id: str
    symbol: str
    side: str
    quantity: Decimal
    price: Decimal
    commission: Decimal
    execution_time: datetime
    trade_date: date


@dataclass(frozen=True, repr=False)
class TradeConfirmations:
    """A complete Flex trade-confirmation interval, including an explicit empty result."""

    account_id: str
    coverage_start: datetime
    coverage_end: datetime
    rows: tuple[TradeConfirmation, ...]


def execution_coverage(
    r: PilotRuntime, cutoff: datetime, now: datetime,
) -> tuple[datetime, tuple[TradeConfirmation, ...]]:
    """Return the start of Gateway history and any overlap with Activity."""
    midnight = datetime.combine(now.astimezone(_ET).date(), time.min, _ET)
    start = midnight
    if r.gateway_connected_since is not None:
        connected = r.gateway_connected_since()
        require(connected.utcoffset() is not None and connected <= now)
        start = min(connected, midnight)
    if cutoff >= start:
        return start, ()
    if r.read_trade_confirmations is None:
        raise ValueError(REVIEW)
    gap = r.read_trade_confirmations(cutoff, start)
    return start, check_coverage(r.namespace.account_id, gap, cutoff, start)


def check_coverage(
    account_id: str, gap: TradeConfirmations, cutoff: datetime, start: datetime,
) -> tuple[TradeConfirmation, ...]:
    require(isinstance(gap, TradeConfirmations) and gap.account_id == account_id)
    require(gap.coverage_start <= cutoff and gap.coverage_end >= start)
    require(isinstance(gap.rows, tuple))
    for row in gap.rows:
        require(isinstance(row, TradeConfirmation) and row.account_id == gap.account_id)
        require(row.execution_time < cutoff)
    return gap.rows
