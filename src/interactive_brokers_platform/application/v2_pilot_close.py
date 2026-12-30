"""Reconcile the entire prior broker interval before QPK can forget its fills."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from itertools import pairwise
from types import MappingProxyType
from typing import Any
from xml.etree.ElementTree import Element

from quant_platform_kit.common.jsonio import canonical_json_bytes, sha256_hex
from quant_platform_kit.common.pilot_reservations import PilotRiskState
from quant_platform_kit.risk.pilot_live_cap import exact_decimal

from .ibkr_flex_executions import _day
from .ibkr_flex_ledger import _statement
from .ibkr_flex_source import _xml_root
from .v2_pilot_baseline import Stage, amount, encode, require
from .v2_pilot_cash_events import PilotFill as CashFill, _interval_events, reconcile_cash_events
from .v2_pilot_config import PilotRuntimeConfig
from .v2_pilot_facts import PilotBaseline, _ET
from .v2_pilot_measurement import Measurement
from .v2_pilot_flows import candidates, last_held, manual_refs


def _positions(statement: Element, account: str, day: date) -> tuple[dict[str, int], Decimal]:
    section, = statement.findall("OpenPositions")
    positions = {}
    unrealized = Decimal(0)
    for row in section:
        fields = row.attrib
        require(row.tag == "OpenPosition" and fields["accountId"] == account and fields["model"] == "")
        require(fields["currency"] == "USD" and fields["assetCategory"] == "STK")
        require(fields["levelOfDetail"] == "SUMMARY" and _day(fields["reportDate"]) == day.isoformat())
        qty = amount(fields["position"])
        symbol = fields["symbol"]
        require(symbol not in positions and qty > 0 and qty == int(qty))
        positions[symbol] = int(qty)
        unrealized += amount(fields["fifoPnlUnrealized"])
    return positions, unrealized


def _nav(statement: Element, account: str, day: date) -> Decimal:
    rows = statement.findall("./EquitySummaryInBase/EquitySummaryByReportDateInBase")
    closing, = [row for row in rows if _day(row.get("reportDate")) == day.isoformat()]
    require(closing.get("accountId") == account and closing.get("model", "") == "")
    require(closing.get("currency") in ("USD", "BASE_SUMMARY"))
    return amount(closing.attrib["total"])


def closing_baselines(m: Measurement, old: PilotBaseline, config: PilotRuntimeConfig) -> list[PilotBaseline]:
    root = _xml_root(m.report.content, endpoint="GetStatement")
    statement = _statement(root, (old.account_id,))
    require(all(len(statement.findall(key)) == 1 for key in ("CashTransactions", "CorporateActions", "StmtFunds")))
    cash = m.ledger["period_cash_facts"]
    require(cash["status"] == "available_period_end" and m.values["RealizedPnL"] == 0)
    positions, unrealized = _positions(statement, old.account_id, m.through)
    days = list(m.sessions)
    dates = {_day(row.get("reportDate")) for row in statement.findall("./EquitySummaryInBase/EquitySummaryByReportDateInBase")}
    closes = {d: _nav(statement, old.account_id, d) for d in days[:-1] if not config.limits.books or d.isoformat() in dates}
    if config.limits.books:
        return candidates(m, statement, old, config.limits, closes, positions, unrealized,
                          amount(cash["values"]["endingCash"]), _cash_fill)
    # A period-end book can stand for earlier closes only across unchanged
    # cash and positions. Later executions and intervening events are refused.
    end = m.sessions[old.trade_date][1].astimezone(_ET)
    require(_interval_events(m.report, old.account_id, end, m.now.astimezone(_ET)) == [])
    offset = closes[m.through] - config.limits.initial_nav_usd - (unrealized - old.initial_unrealized_usd)
    held = last_held(old, [_cash_fill(row) for row in _flex_fills(m, old).values()])
    return [
        replace(old, trade_date=target, flex_through=day, day_start_nav_usd=closes[day],
                observed_at=(m.now if day == m.through else m.sessions[target][0]).astimezone(_ET),
                cash_usd=amount(cash["values"]["endingCash"]), positions=MappingProxyType(positions),
                realized_offset_usd=offset, execution_ids=frozenset(), last_held=held)
        for day, target in pairwise(days)
    ]


def _flex_fills(m: Measurement, old: PilotBaseline) -> dict[str, Any]:
    executions = m.ledger["executions"]
    require(executions["status"] == "available")
    result = {}
    for row in executions["records"]:
        if date.fromisoformat(row["trade_date"]) < old.trade_date:
            continue
        if old.ledger and (row["trade_date"] != old.trade_date.isoformat() or row["asset_category"] == "CASH"):
            continue
        require(row["trade_date"] == old.trade_date.isoformat())
        require(row["asset_category"] == "STK" and row["currency"] == row["commission_currency"] == "USD")
        require(amount(row["taxes"]) == 0)
        result[row["execution_ref"]] = row
    # Confirmations have whole-second precision, like the Gateway request.
    since = old.observed_at.replace(microsecond=0)
    for confirmation in m.confirmations:
        if confirmation.execution_time < since or (old.ledger and confirmation.trade_date != old.trade_date):
            continue
        ref = _ref(old.account_id, confirmation.execution_id)
        require(ref in result)
        event = result[ref]
        require(amount(event["quantity"]) == confirmation.quantity)
        require(amount(event["price"]) == confirmation.price)
        require(amount(event["commission"]) == confirmation.commission)
    return result


def _match(row, event: dict[str, Any], attempt: dict[str, Any]) -> None:
    fill, symbol, side, when, fee, identity = row
    perm, client, number, ref = identity
    require(perm > 0 and number > 0 and ref in ("", attempt["attempt_id"]))
    require(attempt["observation"]["broker_order_id"] == f"{client}:{number}")
    require(event["symbol"] == symbol and event["side"] == ("BUY" if side == "BOT" else "SELL"))
    require(datetime.fromisoformat(event["local_time"]).replace(tzinfo=_ET) == when)
    sign = 1 if side == "BOT" else -1
    require(amount(event["quantity"]) == sign * fill.quantity)
    require(amount(event["price"]) * fill.quantity == fill.notional_usd)
    require(fee is not None and -amount(event["commission"]) == fee)


def _check_totals(attempt, fills) -> None:
    quantity = sum(f.quantity for f in fills)
    gross = sum(f.notional_usd for f in fills)
    require(quantity == exact_decimal(attempt["filled_quantity"], "quantity"))
    if "pilot_resolution" in attempt:
        require(gross == amount(attempt["pilot_resolution"]["filled_notional_usd"]))
    else:
        require(float(gross / quantity) == attempt["observation"]["average_fill_price"])


def _ref(account: str, eid: str) -> str:
    return sha256_hex(f"{account}|{eid}".encode())


def _system_rows(m, old, state, journal, returned, events, account):
    returned = {k: row for k, row in returned.items() if old.observed_at <= row[3] <= m.sessions[old.trade_date][1]}
    statement = _statement(_xml_root(m.report.content, endpoint="GetStatement"), (account,))
    known = {_ref(account, f.execution_id) for f in state.fills}
    manual = manual_refs(statement, account, journal["attempts"], known) & events.keys()
    for ref in manual & returned.keys():
        row = returned[ref]
        require(row[0].order_key.startswith("external/") and not row[5][3])
        require(datetime.fromisoformat(events[ref]["local_time"]).replace(tzinfo=_ET) == row[3])
        require((row[2] == "BOT") == (events[ref]["side"] == "BUY"))
        require(row[1] == events[ref]["symbol"] and row[4] == -amount(events[ref]["commission"]))
        require(row[0].quantity == abs(amount(events[ref]["quantity"])))
        require(row[0].notional_usd == row[0].quantity * amount(events[ref]["price"]))
    require(not manual or not state.pending)
    events = {k: v for k, v in events.items() if k not in manual}
    returned = {k: v for k, v in returned.items() if k not in manual}
    return returned, events


def _verify_fills(m: Measurement, old: PilotBaseline, state: PilotRiskState, events: dict,
                  journal: dict, profile: str) -> None:
    attempts = {f"{a['intent_id']}/{a['order_sha256']}": a for a in journal["attempts"].values()}
    account = old.account_id
    returned = {_ref(account, eid): row for eid, row in m.executions.items()}
    if old.ledger:
        returned, events = _system_rows(m, old, state, journal, returned, events, account)
    require(returned.keys() <= events.keys())
    covered = {ref: row for ref, row in returned.items() if row[3] >= m.coverage_start}
    for ref, row in covered.items():
        _match(row, events[ref], attempts[row[0].order_key])
    for ref, event in events.items():
        when = datetime.fromisoformat(event["local_time"]).replace(tzinfo=_ET)
        require(when <= m.sessions[old.trade_date][1])
        require(when < m.coverage_start or ref in covered)
    # After recovery QPK has pruned the fills. The stage digest still binds
    # the exact Flex rows that passed the QPK and journal checks before CAS.
    if state.trade_date != old.trade_date:
        require(not state.fills)
        return
    require(sum(f.notional_usd for f in state.fills) == state.filled_turnover_usd)
    require({_ref(account, f.execution_id) for f in state.fills} == events.keys())
    grouped: dict[str, list] = {}
    for fill in state.fills:
        ref = _ref(account, fill.execution_id)
        event = events[ref]
        require(ref not in covered or covered[ref][0] == fill)
        require(abs(amount(event["quantity"])) == fill.quantity)
        require(amount(event["price"]) * fill.quantity == fill.notional_usd)
        attempt = attempts[fill.order_key]
        require(attempt["profile"] == profile and attempt["certainty"] == "TERMINAL")
        grouped.setdefault(fill.order_key, []).append(fill)
    for key, fills in grouped.items():
        _check_totals(attempts[key], fills)


def _cash_fill(event: dict) -> CashFill:
    quantity = amount(event["quantity"])
    require(quantity == int(quantity) and quantity != 0 and (quantity > 0) == (event["side"] == "BUY"))
    net = -quantity * amount(event["price"]) + amount(event["commission"])
    return CashFill(event["symbol"], int(quantity), net)


def reconcile_close(
    m: Measurement, config: PilotRuntimeConfig, old: PilotBaseline, state: PilotRiskState, journal: dict,
    staged: Stage | None, candidate: PilotBaseline,
) -> Stage:
    if staged:
        require(replace(candidate, observed_at=staged.candidate.observed_at) == staged.candidate)
        candidate = staged.candidate
    require(candidate.observed_at <= m.now)
    watermark = staged.old_watermark if staged else state.watermark
    fills = _flex_fills(m, old)
    _verify_fills(m, old, state, fills, journal, config.limits.cap_record.binding.strategy_id)
    accounted = {_ref(old.account_id, eid) for eid in old.execution_ids}
    require(accounted <= fills.keys())
    result = reconcile_cash_events(
        candidate.cash_usd - old.cash_usd - (candidate.flow - old.flow),
        previous_at=old.observed_at, current_at=candidate.observed_at,
        funds=candidate.ledger and candidate.ledger["entries"],
        previous_positions=old.positions, current_positions=candidate.positions,
        last_held=old.last_held,
        fills=[_cash_fill(row) for ref, row in fills.items() if ref not in accounted],
        account_id=old.account_id, report=m.report,
    )
    require(result.explained)
    events = _interval_events(m.report, old.account_id, old.observed_at, candidate.observed_at,
                              funds=candidate.ledger and candidate.ledger["entries"])
    if isinstance(events, str):
        raise ValueError("PILOT_FACTS_INCOMPLETE")
    evidence = {ref: {k: v for k, v in row.items() if k != "report_ref"} for ref, row in fills.items()}
    proof = dict(old=encode(old), close=encode(candidate), watermark=watermark.isoformat(), fills=evidence,
                 events=sorted((row.tag, sorted(row.attrib.items())) for row in events))
    stage = Stage(candidate, watermark, sha256_hex(canonical_json_bytes(proof)))
    require(staged is None or staged == stage)
    return stage
