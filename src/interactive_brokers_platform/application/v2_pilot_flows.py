"""Final Activity only. Date-only USD funds are applied at session close."""

from collections import Counter
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

from quant_platform_kit.common.jsonio import sha256_hex

from .ibkr_flex_executions import _day
from .v2_pilot_baseline import amount, require
from .v2_pilot_cash_events import _apply_fills, _apply_split_event, _cash_event_value, _interval_events
from .v2_pilot_facts import _ET


def _funds(statement, account):
    entries = {}
    for row in statement.findall("./StmtFunds/StatementOfFundsLine"):
        code = row.get("activityCode")
        if code not in ("DEP", "WITH", "FX", "FXTRANSACTION") or row.get("currency") != "USD":
            continue
        require(row.get("accountId") == account and not row.get("model") and not row.get("cancelled"))
        key = row.attrib["transactionID"]
        day = _day(row.get("date"))
        value = amount(row.attrib["amount"])
        require(bool(key.strip() and day and value))
        require(code not in ("DEP", "WITH") or (value > 0) == (code == "DEP"))
        record = [day, str(value), code, row.get("reversalOf")]
        require(entries.setdefault(key, record) == record)
    return entries


def booked(statement, old, through):
    start, end = _day(statement.get("fromDate")), _day(statement.get("toDate"))
    require(start <= (old.flex_through + timedelta(days=1)).isoformat() and through.isoformat() <= end)
    prior = old.ledger["entries"]
    entries = _funds(statement, old.account_id)
    for key, row in prior.items():
        if start <= row[0] <= end:
            require(entries.get(key) == row)
    result = dict(prior)
    change = Decimal(0)
    for key, row in sorted(entries.items(), key=lambda item: item[1][0]):
        day, value, _, original = row
        require(start <= day <= end)
        if day < old.pilot_start.isoformat() or day > through.isoformat():
            continue
        if day <= old.flex_through.isoformat():
            require(prior.get(key) == row)
            continue
        require(key not in result)
        if original:
            source = result.get(original) or entries.get(original)
            require(source and source[0] <= day and original != key and amount(source[1]) == -amount(value))
            require(all(item[3] != original for item in result.values()))
        result[key] = row
        change += amount(value)
    return dict(old.ledger, entries=result, flow=str(old.flow + change))


def movements(m, old, through, fills, ledger):
    shares = Counter(old.positions)
    applied = _apply_fills(fills, shares)
    require(applied is not None)
    traded, delta = applied
    events = _interval_events(m.report, old.account_id, old.observed_at, m.sessions[through][1].astimezone(_ET),
                              funds=ledger["entries"])
    require(isinstance(events, list))
    splits = {}
    for row in events:
        if row.tag == "CashTransaction":
            value = _cash_event_value(row, old.positions, shares, traded)
            require(isinstance(value, Decimal))
            delta += value
            if row.get("symbol") == "DBMF":
                units = old.positions.get("DBMF") or shares["DBMF"]
                ledger["income"] = str(Decimal(ledger.get("income", "0")) + value * Decimal(ledger.get("units", "1")) / units)
        else:
            require(_apply_split_event(row, shares, traded, splits) is None)
            if row.get("symbol") == "DBMF":
                ledger["units"] = str(Decimal(ledger.get("units", "1")) * shares["DBMF"] / old.positions["DBMF"])
    require(all(q >= 0 for q in shares.values()))
    return dict(+shares), old.cash_usd + delta + amount(ledger["flow"]) - old.flow


def candidates(m, statement, old, limits, closes, positions, unrealized, cash, fill):
    require(m.ledger["external_flow_facts"]["status"] == "available")
    require(m.ledger["executions"]["status"] == "available")
    result = []
    equity = statement.findall("./EquitySummaryInBase/EquitySummaryByReportDateInBase")
    for day, target in zip(m.sessions, list(m.sessions)[1:], strict=False):
        ledger = booked(statement, old, day)
        fills = [fill(row) for row in m.ledger["executions"]["records"]
                 if row["trade_date"] == day.isoformat() and row["asset_category"] != "CASH"]
        shares, balance = movements(m, old, day, fills, ledger)
        summary, = [row for row in equity if _day(row.get("reportDate")) == day.isoformat()]
        if "cash" in summary.attrib:
            # The statement base total can include converted non-USD balances.
            # Replace the entire cash component with the proved USD bridge.
            closes[day] += balance - amount(summary.attrib["cash"])
        offset = old.realized_offset_usd
        if day == m.through:
            require(balance == cash and shares == positions)
            offset = closes[day] - limits.initial_nav_usd - amount(ledger["flow"]) - unrealized + old.initial_unrealized_usd
        stamp = m.now if day == m.through else m.sessions[target][0]
        old = replace(old, trade_date=target, flex_through=day, day_start_nav_usd=closes[day],
                      observed_at=stamp.astimezone(_ET), cash_usd=balance, positions=shares,
                      realized_offset_usd=offset, execution_ids=frozenset(), ledger=ledger)
        result.append(old)
    return result


def manual_refs(statement, account, attempts, known, keys=()):
    """Exclude all native rows linked to a system order, even if Gateway history has expired."""
    broker_ids = {(a.get("observation") or {}).get("broker_order_id") for a in attempts.values()}
    broker_ids.update(str(identity[2]) for identity in keys)
    refs = set()
    for row in statement.findall("./Trades/Trade"):
        ref = sha256_hex(f"{account}|{row.attrib['ibExecID']}".encode())
        if ref in known or row.get("orderReference") or row.get("orderRef"):
            continue
        if row.get("ibOrderID") and any(str(v).split(":")[-1] == row.get("ibOrderID") for v in broker_ids):
            continue
        refs.add(ref)
    return refs
