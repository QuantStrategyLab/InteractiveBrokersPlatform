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
    entries = _funds(statement, old.account_id)
    dates = {row[0] for row in entries.values()}
    result = {k: v for k, v in old.ledger["entries"].items()
              if not start <= v[0] <= through.isoformat() or v[2] == "BALANCE" and v[0] not in dates}
    for key, row in sorted(entries.items(), key=lambda item: item[1][0]):
        day, value, _, original = row
        require(start <= day <= end)
        if day < old.pilot_start.isoformat() or day > through.isoformat():
            continue
        require(key not in result)
        if original:
            source = result.get(original) or entries.get(original)
            require(source and source[0] <= day and original != key and amount(source[1]) == -amount(value))
            require(all(item[3] != original for item in result.values()))
        result[key] = row
    ledger = dict(old.ledger, entries=result)
    return dict(ledger, flow=str(_total(ledger, through.isoformat())))


def _total(ledger, through):
    return sum((amount(row[1]) for k, row in ledger["entries"].items()
                if row[0] <= through and k not in ledger.get("captured", [])), Decimal(0))


def _conversion(statement, old, difference):
    for row in statement.findall("./CashReport/CashReportCurrency"):
        currency = row.get("currency")
        if currency in ("USD", "BASE_SUMMARY") or not row.get("startingCash"):
            continue
        require(row.get("accountId") == old.account_id and not row.get("model"))
        delta = amount(row.attrib["endingCash"]) - amount(row.attrib["startingCash"])
        lines = statement.findall(f"./StmtFunds/StatementOfFundsLine[@currency='{currency}']")
        delta -= sum(amount(v.attrib["amount"]) for v in lines if v.get("activityCode") in ("DEP", "WITH"))
        if difference * delta < 0:
            return True
    return False


def _captured(ledger, day, total):
    """Deposits that the starting value already contained, whatever their order in the statement."""
    sums = {Decimal(0): []}
    for key, row in ledger["entries"].items():
        if row[0] <= day and row[2] == "DEP":
            for value, keys in list(sums.items()):
                sums.setdefault(value + amount(row[1]), [*keys, key])
    return sums.get(total)


def _bridge(m, statement, old, cash, fill):
    ledger = booked(statement, old, m.through)
    trades = m.ledger["executions"]["records"]
    delta = sum(fill(row).net_cash for row in trades if row["trade_date"] >= old.trade_date.isoformat()
                and row["asset_category"] != "CASH")
    events = _interval_events(m.report, old.account_id, old.observed_at, m.now.astimezone(_ET),
                              funds=ledger["entries"])
    require(isinstance(events, list))
    delta += sum(amount(row.attrib["amount"]) for row in events if row.tag == "CashTransaction")
    difference = cash - old.cash_usd - delta - amount(ledger["flow"]) + old.flow
    if not difference:
        return old, None
    if old.trade_date == old.pilot_start:
        captured = _captured(ledger, old.trade_date.isoformat(), -difference)
        if captured:
            return replace(old, ledger=dict(old.ledger, captured=captured)), None
    if _conversion(statement, old, difference) or difference == m.confirmed:
        return old, difference
    raise ValueError("cash_mismatch")


def _closes(ledger, old, day, nav, equity):
    history = dict(old.ledger.get("closes", {}))
    summaries = {_day(row.get("reportDate")): row for row in equity}
    for prior, (value, flow) in history.items():
        corrected = _total(ledger, prior)
        if corrected != amount(flow):
            row = summaries.get(prior)
            adjusted = amount(row.attrib["total"]) if row is not None else amount(value) + corrected - amount(flow)
            history[prior] = [str(adjusted), str(corrected)]
    history[day.isoformat()] = [str(nav), ledger["flow"]]
    ledger["closes"] = history


def movements(m, old, stamp, fills, ledger):
    shares = Counter(old.positions)
    applied = _apply_fills(fills, shares)
    require(applied is not None)
    traded, delta = applied
    events = _interval_events(m.report, old.account_id, old.observed_at, stamp,
                              funds=ledger["entries"])
    require(isinstance(events, list))
    splits = {}
    for row in events:
        if row.tag == "CashTransaction":
            value = _cash_event_value(row, old.positions, shares, traded, old.last_held, old.observed_at)
            require(isinstance(value, Decimal))
            delta += value
            if row.get("symbol") == "DBMF" and (old.positions.get("DBMF") or shares["DBMF"]):
                units = old.positions.get("DBMF") or shares["DBMF"]
                ledger["income"] = str(Decimal(ledger.get("income", "0")) + value * Decimal(ledger.get("units", "1")) / units)
        else:
            require(_apply_split_event(row, shares, traded, splits) is None)
            if row.get("symbol") == "DBMF":
                ledger["units"] = str(Decimal(ledger.get("units", "1")) * shares["DBMF"] / old.positions["DBMF"])
    require(all(q >= 0 for q in shares.values()))
    return dict(+shares), old.cash_usd + delta + amount(ledger["flow"]) - old.flow


def last_held(old, fills):
    """Remember positive holdings through the session of sale, including intraday round trips."""
    symbols = old.positions.keys() | {f.symbol for f in fills if f.signed_shares > 0}
    return dict(old.last_held) | dict.fromkeys(symbols, old.trade_date)


def candidates(m, statement, old, limits, closes, positions, unrealized, cash, fill):
    require(m.ledger["external_flow_facts"]["status"] == "available")
    require(m.ledger["executions"]["status"] == "available")
    result = []
    equity = statement.findall("./EquitySummaryInBase/EquitySummaryByReportDateInBase")
    old, inferred = _bridge(m, statement, old, cash, fill)
    for day, target in zip(m.sessions, list(m.sessions)[1:], strict=False):
        ledger = booked(statement, old, day)
        if inferred and day == m.through:
            ledger["entries"]["balance/" + day.isoformat()] = [day.isoformat(), str(inferred), "BALANCE", None]
            ledger["flow"] = str(amount(ledger["flow"]) + inferred)
        fills = [fill(row) for row in m.ledger["executions"]["records"]
                 if row["trade_date"] == day.isoformat() and row["asset_category"] != "CASH"]
        # Each close is inclusive. The next interval starts at that same instant.
        stamp = m.sessions[day][1].astimezone(_ET)
        shares, balance = movements(m, old, stamp, fills, ledger)
        summary = next((r for r in equity if _day(r.get("reportDate")) == day.isoformat()), None)
        if summary is None:
            require(day != m.through and not inferred and ledger["entries"] == old.ledger["entries"])
            closes[day] = old.day_start_nav_usd
        elif "cash" in summary.attrib:
            # The statement base total can include converted non-USD balances.
            # Replace the entire cash component with the proved USD bridge.
            closes[day] += balance - amount(summary.attrib["cash"])
        elif day == m.through:
            closes[day] += balance - cash
        _closes(ledger, old, day, closes[day], equity)
        old = replace(old, trade_date=target, flex_through=day, day_start_nav_usd=closes[day],
                      observed_at=stamp, cash_usd=balance, positions=shares,
                      execution_ids=frozenset(), ledger=ledger, last_held=last_held(old, fills))
        if day == m.through:
            # The statement's ending cash can already include next-session income.
            end = m.now.astimezone(_ET)
            shares, balance = movements(m, old, end, (), ledger)
            require(balance == cash and shares == positions)
            offset = closes[day] + balance - old.cash_usd - limits.initial_nav_usd - old.flow
            old = replace(old, observed_at=end, cash_usd=balance, positions=shares,
                          realized_offset_usd=offset - unrealized + old.initial_unrealized_usd)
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
