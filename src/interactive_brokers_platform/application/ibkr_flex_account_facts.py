"""Project the end-of-day balances of one Activity Flex statement for the console."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timezone
from decimal import Decimal
import re
from typing import Any
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from .v2_pilot_broker_reads import _finite_decimal_text, _position_decimal_text
from .ibkr_flex_executions import _day

_SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9./ -]{0,31}\Z", re.ASCII)
_CURRENCY = re.compile(r"[A-Z]{3}\Z", re.ASCII)
_MAX_POSITIONS = 64
# IBKR dates a statement by the New York trading day. The regular close stands for its end.
_CLOSE = time(16, tzinfo=ZoneInfo("America/New_York"))


class AccountFactsError(ValueError):
    """The statement does not hold usable balances; private values are omitted."""


def _money(value: Any) -> str | None:
    """Flex can report nine decimals, the console stores at most eight."""
    text = _finite_decimal_text(value)
    if text is None or len(text.partition(".")[2]) <= 8:
        return text
    return format(Decimal(text).quantize(Decimal("0.00000001")), "f")


def _stock(item: ElementTree.Element, day: str) -> dict[str, str | None] | None:
    symbol, currency = item.get("symbol", "").strip().upper(), item.get("currency", "")
    quantity, value, cost = (_position_decimal_text(item.get(key)) for key in ("position", "positionValue", "costBasisPrice"))
    if _day(item.get("reportDate")) != day or not _SYMBOL.match(symbol) or not _CURRENCY.match(currency) or quantity is None:
        return None
    row = {"symbol": symbol, "quantity": quantity, "market_value": value, "currency": currency}
    return row if cost is None else {**row, "avg_cost": cost}


def project_flex_stock_positions(statement: ElementTree.Element, *, day: str | None) -> list[dict[str, Any]] | None:
    """Stocks and funds at the end of the statement. None means unknown, an empty list means none."""
    sections = statement.findall("OpenPositions")
    if len(sections) != 1 or day is None:
        return None
    if any(item.tag != "OpenPosition" or item.get("model") != "" or item.get("accountId") != statement.get("accountId")
           for item in sections[0]):
        return None
    rows = [_stock(item, day) for item in sections[0] if item.get("levelOfDetail", "").upper() == "SUMMARY"
            and item.get("assetCategory", "").upper() == "STK"]
    if None in rows or len({row["symbol"] for row in rows}) != len(rows) or len(rows) > _MAX_POSITIONS:
        return None
    return sorted(rows, key=lambda row: row["symbol"])


def build_flex_account_facts(
    ledger: Mapping[str, Any], *, target_id: str, source_binding_id: str,
    account_scope: str, expected_account_ids: Sequence[str],
) -> dict[str, Any]:
    if ledger.get("account_ids") != list(expected_account_ids):
        raise AccountFactsError("identity_mismatch")
    period, currency = ledger["period"], ledger.get("account_base_currency")
    cash = ledger["period_cash_facts"]
    nav = (ledger.get("native_nav_change") or {}).get("components", {}).get("endingValue")
    total = _money(nav if nav is not None else (ledger.get("ending_valuation") or {}).get("amount"))
    if (total is None or cash["status"] != "available_period_end" or not period.get("to")
            or not isinstance(currency, str) or not _CURRENCY.match(currency)):
        raise AccountFactsError("balances_unavailable")
    at = datetime.combine(date.fromisoformat(period["to"]), _CLOSE).astimezone(timezone.utc)
    result = {
        "schema_version": "ibkr_account_snapshot_history.v1", "snapshot_schema_version": "ibkr_account_snapshot.v1",
        "account_scope": account_scope, "target_id": target_id,
        "source_binding": {"kind": "deployment_runtime_account", "status": "bound", "id": source_binding_id},
        "observed_started_at": at.isoformat(), "observed_finished_at": at.isoformat(), "snapshot_atomic": False,
        "observation_date": at.date().isoformat(), "account_ids": list(expected_account_ids),
        "broker_reported_balances": [{"currency": currency, "net_assets": total}],
        "cash": [{"currency": cash["currency"], "cash_balance": _money(cash["values"]["endingCash"]),
                  "source_tag": "CashBalance"}],
    }
    positions = ledger.get("stock_positions")
    if positions is not None:
        result.update(broker_reported_positions=positions, broker_reported_positions_scope="stocks_only",
                      broker_reported_positions_complete=True)
    return result
