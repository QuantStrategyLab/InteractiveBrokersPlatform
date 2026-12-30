"""Offline pilot reconciliation against synthetic Activity Flex statements."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from xml.etree import ElementTree as ET

import pytest

from interactive_brokers_platform.application.ibkr_flex_source import FlexReport
from interactive_brokers_platform.application.v2_pilot_cash_events import (
    CashEventResult,
    PilotFill,
    reconcile_cash_events,
)


def _cash(amount="3.25", kind="Dividends", symbol="AAA", **fields):
    return ET.Element("CashTransaction", type=kind, symbol=symbol, amount=amount, **fields)


def _split(ratio="2 FOR 1", quantity="10", kind="FS", symbol="AAA"):
    return ET.Element("CorporateAction", type=kind, symbol=symbol, quantity=quantity,
                      description=f"{symbol} SPLIT {ratio} ({symbol}, Example)")


def _report(*rows: ET.Element, conflicting_section: str | None = None) -> FlexReport:
    root = ET.Element("FlexQueryResponse", type="AF")
    statement = ET.SubElement(ET.SubElement(root, "FlexStatements"), "FlexStatement",
                              accountId="synthetic")
    cash = ET.SubElement(statement, "CashTransactions")
    actions = ET.SubElement(statement, "CorporateActions")
    if conflicting_section:
        statement.findall(conflicting_section)[0].set("accountId", "other")
    for index, row in enumerate(rows):
        row.attrib.setdefault("transactionID", str(index))
        row.attrib.setdefault("accountId", "synthetic")
        row.attrib.setdefault("currency", "USD")
        row.attrib.setdefault("dateTime", "20260105;110000")
        (cash if row.tag == "CashTransaction" else actions).append(row)
    return FlexReport("synthetic", ET.tostring(root))


def _check(delta: str, *rows: ET.Element, before=None, after=None, fills=(), last_held=None,
           conflicting_section=None) -> CashEventResult:
    return reconcile_cash_events(
        Decimal(delta),
        previous_at=datetime(2026, 1, 5, 10, tzinfo=timezone.utc),
        current_at=datetime(2026, 1, 5, 12, tzinfo=timezone.utc),
        previous_positions={"AAA": 10} if before is None else before,
        current_positions={"AAA": 10} if after is None else after,
        fills=fills,
        last_held=last_held,
        account_id="synthetic",
        report=_report(*rows, conflicting_section=conflicting_section) if rows else None,
    )


def test_dividend_and_withholding():
    assert _check("3.25", _cash()).explained
    assert _check("2.55", _cash(), _cash("-0.70", "Withholding Tax")).explained
    assert _check("-0.70", _cash("-0.70", "Withholding Tax")).explained


@pytest.mark.parametrize("days", [-1, 0, 1, 60, 61])
def test_recent_holding_only_explains_dividend_and_tax(days):
    held = {"AAA": datetime(2026, 1, 5).date() - timedelta(days=days)}
    args = dict(before={}, after={}, last_held=held)
    result = _check("2.55", _cash(), _cash("-0.70", "Withholding Tax"), **args)
    assert result.explained == (0 <= days <= 60)
    assert not _check("3.25", _cash(kind="Other"), **args).explained
    assert not _check("3.25", _cash(symbol="BBB"), **args).explained


def test_cash_change_requires_exact_amount_and_held_symbol():
    assert _check("3.25").reason == "cash_mismatch"
    assert _check("3.24", _cash()).reason == "cash_mismatch"
    assert _check("3.25", _cash(symbol="BBB")).reason == "cash_symbol_mismatch"
    assert not _check("0", _cash(), _cash("-3.25", "Withholding Tax", "BBB")).explained


@pytest.mark.parametrize(("amount", "kind"), [
    ("3.25", "Deposits/Withdrawals"),
    ("3.25", "Withholding Tax"),
    ("-3.25", "Dividends"),
    ("NaN", "Dividends"),
])
def test_unqualified_cash_cannot_explain_balance(amount, kind):
    result = _check(amount if amount != "NaN" else "0", _cash(amount, kind))
    assert result.reason in {"invalid_cash_amount", "unsupported_cash_event"}


@pytest.mark.parametrize(("action", "shares"), [
    (_split(), 20),
    (_split("1 FOR 10", "-9", "RS"), 1),
])
def test_verified_split_returns_new_share_basis(action, shares):
    before = {"AAA": 10}
    result = _check("0", action, before=before, after={"AAA": shares})
    assert result.explained
    assert result.split_positions == {"AAA": shares}
    assert before == {"AAA": 10}


@pytest.mark.parametrize("action", [
    _split("3 FOR 1"),
    _split(quantity="20"),
    _split("1 FOR 3", "-7", "RS"),
    _split(kind="RS"),
    _split(symbol="BBB"),
    _split("unknown"),
    _split("2 FOR 1.5"),
])
def test_split_requires_ratio_quantity_direction_and_symbol(action):
    assert _check("0", action, after={"AAA": 20}).reason == "split_mismatch"


def test_no_partial_position_update_on_mismatch():
    assert _check("0", after={"AAA": 20}).reason == "position_mismatch"
    assert _check("0", _split(), after={"AAA": 19}).reason == "position_mismatch"
    result = _check("1", _split(), after={"AAA": 20})
    assert result.reason == "cash_mismatch"
    assert result.split_positions == {}


def test_same_day_events_and_fills_are_reconciled_together():
    result = _check(
        "-2.45", _cash(), _cash("-0.70", "Withholding Tax"), _cash("1", symbol="BBB"), _split(),
        before={"AAA": 10, "BBB": 2},
        after={"AAA": 20, "BBB": 3},
        fills=(PilotFill("BBB", 2, Decimal("-10.25")), PilotFill("BBB", -1, Decimal("4.25"))),
    )
    assert result.explained
    assert result.split_positions == {"AAA": 20}


def test_snapshot_caller_passes_full_cash_delta_even_when_zero():
    previous_cash = current_cash = Decimal("100")
    positions = {"AAA": 10}
    result = reconcile_cash_events(
        current_cash - previous_cash,
        previous_at=datetime(2026, 1, 5, 10, tzinfo=timezone.utc),
        current_at=datetime(2026, 1, 5, 12, tzinfo=timezone.utc),
        previous_positions=positions,
        current_positions={"AAA": 20, "BBB": 1},
        fills=(PilotFill("BBB", 1, Decimal("-3.25")),),
        account_id="synthetic",
        report=_report(_cash("3.25"), _split()),
    )
    assert result.explained, result.reason
    positions.update(result.split_positions)
    assert positions == {"AAA": 20}


def test_even_offsetting_fills_preclude_a_split_on_that_symbol():
    fills = (PilotFill("AAA", 1, Decimal("-5.15")), PilotFill("AAA", -1, Decimal("5")))
    assert _check("-0.15", fills=fills).explained
    assert _check("-0.15", _split(), after={"AAA": 20}, fills=fills).reason == "ambiguous_split"


def test_interval_is_open_at_previous_snapshot_and_closed_at_current():
    assert _check(
        "3.25", _cash(dateTime="20260105;100000"),
        _cash(dateTime="2026-01-05T13:00:00+01:00"), _cash(dateTime="20260105;120001"),
    ).explained
    assert _check("3.25", _cash(dateTime="20260104;110000")).reason == "cash_mismatch"


def test_separate_zone_offsets_determine_interval_membership():
    assert _check("3.25", _cash(timeZone="-0500")).reason == "cash_mismatch"
    assert _check("0", _cash(dateTime="20260105;110000", timezone="+01:00")).explained
    assert _check("3.25", _cash(dateTime="20260105;070000", timeZone="-0500")).explained
    assert _check("3.25", _cash(timeZone="UTC", timezone="+0000")).explained


@pytest.mark.parametrize("fields", [
    {"timeZone": "-0500", "timezone": "UTC"},
    {"dateTime": "2026-01-05T11:00:00Z", "timeZone": "-0500"},
    {"timezone": "unknown"},
    {"timeZone": "+2460"},
])
def test_conflicting_or_unknown_event_zone_is_invalid(fields):
    assert _check("3.25", _cash(**fields)).reason == "invalid_event_time"


@pytest.mark.parametrize("section", ["CashTransactions", "CorporateActions"])
def test_conflicting_container_account_rejects_event_and_split(section):
    result = _check("3.25", _cash(), _split(), after={"AAA": 20}, conflicting_section=section)
    assert result.reason == "event_scope_mismatch"
    assert result.split_positions == {}


def test_unverified_or_repeated_rows_do_not_count():
    assert not _check("3.25", _cash(dateTime="20260105")).explained
    assert not _check("3.25", _cash(accountId="other")).explained
    assert not _check("3.25", _cash(currency="EUR")).explained
    assert not _check("6.50", _cash(transactionID="same"), _cash(transactionID="same")).explained
