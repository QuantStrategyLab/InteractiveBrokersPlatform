"""Reconcile each pilot snapshot interval, even when cash is unchanged (e.g. a split).

Pass reconcile_cash_events the full USD cash delta (current minus previous),
both position snapshots, deduplicated fills for (previous_at, current_at] and
the account's Activity Flex report. Only this function accounts for fill net
cash, exactly once. The caller must not subtract fills from the cash delta.

Check result.explained before applying result.split_positions as the new
share counts. On failure, propagate result.reason and apply no adjustments.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from xml.etree.ElementTree import Element

from interactive_brokers_platform.application.ibkr_flex_executions import _number
from interactive_brokers_platform.application.ibkr_flex_ledger import (
    _CASHFLOW_ZONE_FIELDS,
    _cashflow_datetime_format,
    _cashflow_timezone_format,
    _statement,
)
from interactive_brokers_platform.application.ibkr_flex_source import (
    CONFIGURED_COVERAGE_SECTIONS,
    FlexReport,
    FlexSourceError,
    _native_accounts_match,
    _xml_root,
    verify_report_accounts,
)


@dataclass(frozen=True)
class PilotFill:
    """One deduplicated fill. Buys add shares and consume cash, including fees."""

    symbol: str
    signed_shares: int
    net_cash: Decimal


@dataclass(frozen=True)
class CashEventResult:
    """Only a fully reconciled interval supplies new share counts for split symbols."""

    reason: str | None = None
    split_positions: Mapping[str, int] = field(default_factory=dict)

    @property
    def explained(self) -> bool:
        return self.reason is None


def _event_time(row: Element, reference: datetime) -> datetime | None:
    value = row.get("dateTime", "")
    kind = _cashflow_datetime_format(value)
    if kind not in {"local_datetime", "offset_datetime", "utc_datetime"}:
        return None
    try:
        event = datetime.fromisoformat(value)
    except ValueError:
        return None
    for name in _CASHFLOW_ZONE_FIELDS:
        zone = row.get(name)
        if zone is None:
            continue
        zone_kind = _cashflow_timezone_format(zone)
        if zone_kind == "utc_label":
            tz = timezone.utc
        elif zone_kind == "numeric_offset":
            tz = datetime.strptime(zone, "%z").tzinfo
        else:
            return None
        if event.tzinfo is not None and event.tzinfo != tz:
            return None
        event = event.replace(tzinfo=tz)
    return event if event.tzinfo else event.replace(tzinfo=reference.tzinfo)


def _fund_copy(row, funds, account):
    if funds is None or row.tag != "CashTransaction":
        return False
    if row.get("currency") != "USD":
        return True
    copy = funds.get(row.get("transactionID"))
    if copy and (Decimal(row.attrib["amount"]) != Decimal(copy[1]) or row.get("accountId") != account):
        raise ValueError("flow_identity_conflict")
    return bool(copy)


def _interval_events(
    report: FlexReport | None, account_id: str, previous_at: datetime, current_at: datetime, *, funds=None,
) -> list[Element] | str:
    if report is None:
        return []
    try:
        verify_report_accounts(report, expected_account_ids=(account_id,))
        root = _xml_root(report.content, endpoint="GetStatement")
        statement = _statement(root, (account_id,))
    except FlexSourceError:
        return "invalid_flex_report"
    if root.get("type") != "AF":
        return "invalid_flex_report"

    sections = ("CashTransactions", "CorporateActions")
    if not _native_accounts_match(statement, account_id, sections):
        return "event_scope_mismatch"
    return _scoped_events(statement, account_id, previous_at, current_at, funds, sections)


def _scoped_events(statement, account_id, previous_at, current_at, funds, sections):
    events = []
    seen: set[str] = set()
    for section in sections:
        for row in statement.findall(f"./{section}/*"):
            if row.tag != CONFIGURED_COVERAGE_SECTIONS[section]:
                return "unsupported_flex_row"
            if _fund_copy(row, funds, account_id):
                continue
            when = _event_time(row, previous_at)
            if when is None:
                return "invalid_event_time"
            if not previous_at < when <= current_at:
                continue
            identity = row.get("transactionID", "").strip()
            if not identity or identity in seen:
                return "invalid_event_identity"
            seen.add(identity)
            if (row.get("accountId") != account_id or row.get("currency") != "USD"
                    or row.get("assetCategory", "STK") != "STK"):
                return "event_scope_mismatch"
            events.append(row)
    return events


def _split_position(row: Element, shares: int) -> int | None:
    # The signed Flex quantity is the change, not the new balance. Check it
    # independently against the announced ratio, without rounding odd lots.
    ratio = re.search(r"\bSPLIT\s+(\d+)\s+FOR\s+(\d+)\b(?!\.\d)", row.get("description", ""), re.I)
    quantity = _number(row.get("quantity"))
    if not ratio or not quantity or shares <= 0:
        return None
    new, old = map(int, ratio.groups())
    if not (
        (0 < old < new and row.get("type") == "FS")
        or (0 < new < old and row.get("type") == "RS")
    ):
        return None
    adjusted, remainder = divmod(shares * new, old)
    if remainder or adjusted - shares != Decimal(quantity):
        return None
    return adjusted


def _invalid_interval(previous_at: datetime, current_at: datetime) -> bool:
    return (previous_at.tzinfo is None or current_at.tzinfo != previous_at.tzinfo
            or current_at <= previous_at)


def _invalid_snapshot(
    cash_delta: Decimal,
    previous_positions: Mapping[str, int],
    current_positions: Mapping[str, int],
) -> bool:
    return not cash_delta.is_finite() or any(
        not symbol or type(shares) is not int or shares < 0
        for positions in (previous_positions, current_positions)
        for symbol, shares in positions.items()
    )


def _apply_fills(
    fills: Sequence[PilotFill], expected: Counter[str],
) -> tuple[set[str], Decimal] | None:
    """Add fills to expected shares; return (traded symbols, net cash) or None if invalid."""
    traded: set[str] = set()
    expected_cash = Decimal(0)
    for fill in fills:
        if (not fill.symbol or type(fill.signed_shares) is not int or not fill.signed_shares
                or not fill.net_cash.is_finite()):
            return None
        traded.add(fill.symbol)
        expected[fill.symbol] += fill.signed_shares
        expected_cash += fill.net_cash
    return traded, expected_cash


def _cash_event_value(
    row: Element,
    previous_positions: Mapping[str, int],
    current_positions: Mapping[str, int],
    traded: set[str],
    last_held: Mapping[str, date] | None = None,
    reference: datetime | None = None,
) -> Decimal | str:
    """Return the dividend or withholding amount, or a failure reason."""
    symbol = row.get("symbol", "")
    if not (previous_positions.get(symbol) or current_positions.get(symbol) or symbol in traded):
        when = _event_time(row, reference) if reference else None
        held = last_held.get(symbol) if last_held else None
        if not held or not when or not reference or not 0 <= (when.astimezone(reference.tzinfo).date() - held).days <= 60:
            return "cash_symbol_mismatch"
    amount = _number(row.get("amount"), fee=True)
    if amount is None:
        return "invalid_cash_amount"
    value = Decimal(amount)
    if not (
        (row.get("type") == "Dividends" and value > 0)
        or (row.get("type") == "Withholding Tax" and value < 0)
    ):
        return "unsupported_cash_event"
    return value


def _apply_split_event(
    row: Element, expected: Counter[str], traded: set[str], splits: dict[str, int],
) -> str | None:
    """Record a split in expected and splits; return a failure reason or None."""
    symbol = row.get("symbol", "")
    if symbol in traded or symbol in splits:
        return "ambiguous_split"
    adjusted = _split_position(row, expected[symbol])
    if adjusted is None:
        return "split_mismatch"
    splits[symbol] = expected[symbol] = adjusted
    return None


def reconcile_cash_events(
    cash_delta: Decimal,
    *,
    previous_at: datetime,
    current_at: datetime,
    previous_positions: Mapping[str, int],
    current_positions: Mapping[str, int],
    fills: Sequence[PilotFill],
    account_id: str,
    report: FlexReport | None, funds=None,
    last_held: Mapping[str, date] | None = None,
) -> CashEventResult:
    """Explain (previous_at, current_at] without changing either snapshot.

    Pass the full USD cash change, whole-share positions and same-interval
    fills from the verified account. Both timestamps must be expressed in
    the configured Flex time zone for native local dateTime values.
    """
    if _invalid_interval(previous_at, current_at):
        return CashEventResult("invalid_interval")
    if _invalid_snapshot(cash_delta, previous_positions, current_positions):
        return CashEventResult("invalid_snapshot")

    expected = Counter(previous_positions)
    applied = _apply_fills(fills, expected)
    if applied is None:
        return CashEventResult("invalid_fill")
    traded, expected_cash = applied

    splits: dict[str, int] = {}
    events = _interval_events(report, account_id, previous_at, current_at, funds=funds)
    if isinstance(events, str):
        return CashEventResult(events)
    for row in events:
        if row.tag == "CashTransaction":
            value = _cash_event_value(row, previous_positions, current_positions, traded, last_held, previous_at)
            if isinstance(value, str):
                return CashEventResult(value)
            expected_cash += value
        else:
            reason = _apply_split_event(row, expected, traded, splits)
            if reason is not None:
                return CashEventResult(reason)

    if expected != Counter(current_positions):
        return CashEventResult("position_mismatch")
    if expected_cash != cash_delta:
        return CashEventResult("cash_mismatch")
    return CashEventResult(split_positions=splits)
