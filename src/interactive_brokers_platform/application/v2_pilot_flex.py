"""Private, account-bound Activity and execution-level Trade Confirmation reads."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import json
import logging
import re
import time as clock
from typing import Any
from xml.etree.ElementTree import Element

import pandas_market_calendars as mcal

from . import ibkr_flex_source as flex
from .ibkr_flex_executions import _correction, _day, _local_time, _number, _text
from .v2_pilot_baseline import REVIEW, require
from .v2_pilot_coverage import TradeConfirmation, TradeConfirmations
from .v2_pilot_facts import _ET
from .v2_pilot_flex_route import flex_session
from .v2_pilot_wiring_config import PilotWiringError

TOKEN = "IBKR_FLEX_TOKEN"
ACTIVITY = "IBKR_FLEX_QUERY_ID"
CONFIRMATIONS = "IBKR_FLEX_TRADE_CONFIRMATION_QUERY_ID"
# IBKR allows one request per second and ten per minute for each token.
_REQUEST_GAP_SECONDS = 7
_COLLECT_SECONDS = 60
_sleep = clock.sleep
_ACTIVITY_EVIDENCE = {
    "FlexStatement", "AccountInformation", "StmtFunds", "CashTransactions", "CorporateActions",
    "Trades", "OpenPositions", "EquitySummaryInBase", "CashReport",
}


class FlexEvidenceError(ValueError):
    def __init__(self, reason: str):
        super().__init__(REVIEW)
        self.reason = reason


def _secret(env: Mapping[str, str], name: str) -> str:
    value = env.get(name)
    pattern = r"[!-~]+" if name == TOKEN else r"[0-9]+"
    if not isinstance(value, str) or not re.fullmatch(pattern, value) or (name != TOKEN and not value.strip("0")):
        raise PilotWiringError("flex_configuration_invalid", name)
    return value


def _date(value: str) -> date:
    day = _day(value)
    if day is None:
        raise ValueError(REVIEW)
    return date.fromisoformat(day)


def _timestamp(value: str, booked: date) -> datetime:
    stamp = _local_time(value, booked.isoformat(), us_overnight=True)
    if stamp is None:
        raise ValueError(REVIEW)
    local = datetime.fromisoformat(stamp).replace(tzinfo=_ET)
    require(local.utcoffset() == local.replace(fold=1).utcoffset())
    return local


def _decimal(value: str, *, fee: bool = False) -> Decimal:
    require(_number(value, fee=fee) is not None)
    return Decimal(value)


def _row(row: Element, account: str) -> TradeConfirmation:
    a = row.attrib
    require(row.tag == "TradeConfirm" and not len(row) and a["accountId"] == account)
    require(a["levelOfDetail"] == "EXECUTION" and a["assetCategory"] == "STK")
    require(a["currency"] == a["commissionCurrency"] == "USD" and not _correction(row))
    require(_text(a["execID"], 128) and _text(a["symbol"], 32))
    booked = _date(a["tradeDate"])
    stamp = _timestamp(a["dateTime"], booked)
    side, qty, price = a["buySell"], _decimal(a["quantity"]), _decimal(a["price"])
    require(side in ("BUY", "SELL") and qty != 0 and (qty > 0) == (side == "BUY") and price > 0)
    return TradeConfirmation(a["execID"], account, a["symbol"], side, qty, price,
                             _decimal(a["commission"], fee=True), stamp, booked)


def _section(report: flex.FlexReport, account: str) -> tuple[Element, Element]:
    root = flex._xml_root(report.content, endpoint="GetStatement")
    statements, = root
    statement, = statements
    section, = statement
    require(root.tag == "FlexQueryResponse" and root.get("type") in {"TC", "TCF"})
    require(set(root.attrib) <= {"type", "queryName"} and statements.tag == "FlexStatements")
    require(set(statements.attrib) <= {"count"})
    require(set(statement.attrib) <= {"accountId", "fromDate", "toDate", "period", "whenGenerated", "status"})
    require(set(section.attrib) <= {"count"})
    require(statements.get("count", "1") == "1" and statement.tag == "FlexStatement")
    require(statement.get("accountId") == account and section.tag == "TradeConfirms")
    # IBKR live XML omits ``status`` on final statements; reject any explicit non-Final status.
    if (status := statement.get("status")) is not None and status != "Final":
        raise FlexEvidenceError("TRADE_CONFIRMATION_NOT_FINAL")
    require(section.get("count", str(len(section))) == str(len(section)))
    for node in root.iter():
        require(node.get("status", "Final") == "Final" and node.get("accountId", account) == account)
        require(not (node.text or "").strip() and not (node.tail or "").strip())
        require(not {"partial", "pending", "truncated", "errorCode"} & node.attrib.keys())
    return statement, section


def _conversion(row, account):
    if row.get("assetCategory") != "CASH":
        return False
    require(row.tag == "TradeConfirm" and row.get("accountId") == account and not _correction(row))
    require(not row.get("orderReference") and not row.get("orderRef"))
    return True


def _parse(report: flex.FlexReport, account: str, start: datetime, end: datetime, automatic=False) -> TradeConfirmations:
    statement, section = _section(report, account)
    first, last = (_date(statement.attrib[k]) for k in ("fromDate", "toDate"))
    raw = statement.attrib["whenGenerated"]
    generated = _timestamp(raw, _date(re.split("[;T]", raw)[0]))
    # Dates select bookings. At 20:00 ET a fill can already belong to tomorrow.
    lower = datetime.combine(first, time.min, _ET)
    upper = min(datetime.combine(last, time(20), _ET), generated)
    if not lower <= start < end <= upper:
        raise FlexEvidenceError("TRADE_CONFIRMATION_GAP")
    rows = [_row(row, account) for row in section if not (automatic and _conversion(row, account))]
    require(len({r.execution_id for r in rows}) == len(rows))
    require(all(first <= r.trade_date <= last and r.execution_time <= generated for r in rows))
    return TradeConfirmations(account, lower, upper, tuple(rows))


def require_final_activity(report: flex.FlexReport) -> None:
    root = flex._xml_root(report.content, endpoint="GetStatement")
    require(root.tag == "FlexQueryResponse" and root.get("type") == "AF")
    for node in root.iter():
        if (status := node.get("status")) is not None and status != "Final":
            section = node.tag if node.tag in _ACTIVITY_EVIDENCE else "Other"
            raise FlexEvidenceError("ACTIVITY_NOT_FINAL_" + section)
        require(not {"partial", "pending", "provisional", "truncated", "errorCode"} & node.attrib.keys())


def _holiday_span(report: flex.FlexReport) -> tuple[str, str] | None:
    """IBKR also closes a statement on a weekday holiday. Its book is compared with exchange sessions, so
    return the same period up to the last session. The next report then brings what the holiday booked."""
    statement, = flex._xml_root(report.content, endpoint="GetStatement").iter("FlexStatement")
    first, last = (_date(statement.attrib[k]) for k in ("fromDate", "toDate"))
    session = [day.date() for day in mcal.get_calendar("NYSE").valid_days(last - timedelta(days=10), last)][-1]
    return None if session == last else (min(first, session).isoformat(), session.isoformat())


def _log_failure(name: str, exc: Exception) -> None:
    """The diagnostic is a closed set of codes and counts. Exception text can hold private values, so leave it out."""
    detail = dict(getattr(exc, "safe_diagnostic", {}))
    if isinstance(exc, FlexEvidenceError):
        detail["reason"] = exc.reason
    logging.getLogger(__name__).error(
        "pilot_flex_failed report=%s error=%s detail=%s", name, type(exc).__name__, json.dumps(detail, sort_keys=True),
    )


def flex_readers(
    account: str, env: Mapping[str, str], automatic: bool = False, *,
    sleep: Callable[[float], None] | None = None, monotonic: Callable[[], float] = clock.monotonic,
) -> tuple[
    Callable[[], flex.FlexReport], Callable[[datetime, datetime], TradeConfirmations],
]:
    token, activity, confirmations = (_secret(env, name) for name in (TOKEN, ACTIVITY, CONFIRMATIONS))
    if activity.lstrip("0") == confirmations.lstrip("0"):
        raise PilotWiringError("flex_query_overlap")

    pause, requested, session = sleep or _sleep, False, flex_session(env)

    def download(query: str, *, from_date: str | None = None, to_date: str | None = None) -> flex.FlexReport:
        nonlocal requested
        if requested:  # Both reports share one token.
            pause(_REQUEST_GAP_SECONDS)
        requested = True
        request = flex.request_activity_flex_report(
            token=token, query_id=query, session=session, from_date=from_date, to_date=to_date,
        )
        deadline = monotonic() + _COLLECT_SECONDS
        while True:
            pause(_REQUEST_GAP_SECONDS)
            try:
                return flex.collect_activity_flex_xml(request, session=session)
            except flex.FlexReportPending:
                if monotonic() + _REQUEST_GAP_SECONDS >= deadline:
                    raise

    def logged(name: str, read: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: datetime) -> Any:
            try:
                return read(*args)
            except Exception as exc:
                _log_failure(name, exc)
                raise
        return call

    def read_period(start, end) -> flex.FlexReport:
        report = download(activity, from_date=start, to_date=end)
        flex.verify_report_accounts(report, expected_account_ids=(account,))
        require_final_activity(report)
        return report

    def read_flex(start=None, end=None) -> flex.FlexReport:
        report = read_period(start, end)
        span = _holiday_span(report) if end is None else None
        return read_period(*span) if span else report

    def read_trade_confirmations(start: datetime, end: datetime) -> TradeConfirmations:
        require(start.utcoffset() is not None and end.utcoffset() is not None and start < end)
        local_end = end.astimezone(_ET)
        last = local_end.date() + timedelta(days=int(local_end.time() > time(20)))
        report = download(
            confirmations,
            from_date=start.astimezone(_ET).date().isoformat(), to_date=last.isoformat(),
        )
        try:
            return _parse(report, account, start, end, automatic)
        except FlexEvidenceError:
            raise
        except (KeyError, ValueError, OverflowError):
            raise ValueError(REVIEW) from None

    return logged("activity", read_flex), logged("trade_confirmations", read_trade_confirmations)
