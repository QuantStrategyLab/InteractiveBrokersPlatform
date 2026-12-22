"""Consecutive scheduler calls against the pilot journal and synthetic IB books."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
from unittest.mock import Mock

import pytest
from ib_insync import OrderStatus, Position, Stock, Trade

from interactive_brokers_platform.application.v2_pilot_order_keys import order_key_reader
from interactive_brokers_platform.application.v2_pilot_plan import V2Weights, build_pilot_planner
from interactive_brokers_platform.entrypoints.v2_pilot_live import run_pilot_live
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests.pilot_live_support import Harness
from tests.test_v2_pilot_facts import DAY, fill
from tests.test_v2_pilot_live_working_settlement import _count_reserves


def _configure(pilot, weights):
    plan = build_pilot_planner(lambda *_: V2Weights(weights, weights, True, ()))
    pilot.runtime = replace(pilot.runtime, plan=plan, read_order_keys=order_key_reader(
        pilot.runtime, pilot.ib, pilot.runtime.now,
    ))
    place = pilot.ib.placeOrder

    def accept(contract, order):
        trade = place(contract, order)
        order.orderId += len(pilot.ib.writes) - 1
        order.permId = 14 + order.orderId
        return trade

    pilot.ib.placeOrder = accept
    pilot.initialize()


def _call(pilot, submissions, *, smoke=False, settled=False):
    before = len(pilot.ib.writes)
    attempts = set(pilot.risk.session.read_state()["attempts"])
    entry = run_pilot_live if pilot.runtime.guard.mode == "pilot_live" else run_pilot_rehearsal
    receipt = entry(signal_date=DAY, runtime=pilot.runtime)
    assert receipt.status == "completed", receipt.reasons
    assert receipt.evidence is not None
    assert len(pilot.ib.writes) - before == receipt.evidence.submitted == submissions
    assert len(set(pilot.risk.session.read_state()["attempts"]) - attempts) == submissions
    assert receipt.evidence.smoke is smoke
    if settled:
        assert receipt.evidence.reconciliation.orders == "settled"
        assert not pilot.risk.read_state().pending
    return receipt.evidence


def _fill_buy(pilot, quantity=None):
    ib = pilot.ib
    contract, order = ib.writes[-1]
    assert order.action == "BUY"
    for _ in range(order.totalQuantity if quantity is None else quantity):
        row = fill(f"fill-{len(ib.executions)}", price=order.lmtPrice, fee=0)
        row.contract = contract
        ex = row.execution
        ex.acctNumber, ex.orderRef, ex.permId, ex.orderId = order.account, order.orderRef, order.permId, order.orderId
        ib.executions.append(row)
    ib.active = []
    held = sum(row.contract.symbol == contract.symbol for row in ib.executions)
    ib.positions = [p for p in ib.positions if p.contract.symbol != contract.symbol]
    ib.positions.append(Position(order.account, contract, held, order.lmtPrice))
    cash = 1000 - sum(Decimal(str(row.execution.price)) for row in ib.executions)
    ib.values["TotalCashValue"].value = str(cash)
    ib.values["SettledCash"].value = str(cash - 10)


def _three_symbols(monkeypatch, *, paper=False):
    pilot = Harness(monkeypatch, paper=paper)
    name = "pilot-execution-limits.v1"
    limits = json.loads(pilot.docs[name])
    for symbol, signal, pin in (("QNDX", "QQQ", 124), ("GLDM", "GLD", 125)):
        limits["allowed_symbols"].append(symbol)
        limits["max_position_usd_by_symbol"][symbol] = "300"
        limits["nominal_caps"][symbol] = 0.3
        limits["product_leverage_factors"][symbol] = 1
        limits["execution_universe"][symbol] = dict(signal_symbol=signal, con_id=pin, primary_exchange="TEST")
    limits["max_positions"] = 3
    pilot.docs[name] = json.dumps(limits)
    if approval := pilot.runtime.paper_approval:
        pilot.runtime = replace(pilot.runtime, paper_approval=replace(approval, limits=pilot.runtime.approved().limits))
    _configure(pilot, dict.fromkeys(("GLD", "QLD", "QQQ"), 0.1))
    return pilot


@pytest.mark.parametrize("paper", [True, False], ids=["paper", "live"])
@pytest.mark.parametrize("fault", ["average_cost", "dual_pnl"])
def test_incomplete_final_loss_sample_holds_lease_through_rebound(monkeypatch, paper, fault):
    from tests.test_v2_pilot_day_roll import _assert_lease_refuses
    from tests.test_v2_pilot_requote import _tick

    pilot = _three_symbols(monkeypatch, paper=paper)
    weights = {"GLD": 0.105, "QLD": 0.1, "QQQ": 0.1}
    pilot.runtime = replace(pilot.runtime, max_observation_gap=timedelta(seconds=420),
                            plan=build_pilot_planner(lambda *_: V2Weights(weights, weights, True, ())))
    pilot.seed_baseline()
    pilot.quote = replace(pilot.quote, bid=5, ask=5, trade_price=5)
    ib = pilot.ib
    for smoke in (True, False):
        _tick(pilot, 300)
        _call(pilot, 1, smoke=smoke)
        _fill_buy(pilot)
    assert [(c.symbol, o.totalQuantity) for c, o in ib.writes] == [("GLDM", 1), ("GLDM", 20)]

    def final_loss():
        ib.values["NetLiquidation"].value = "970"
        ib.values["UnrealizedPnL"].value = "-30"
        if fault == "dual_pnl":
            ib.dual_updates("UnrealizedPnL", "-30", "-30.01")
        else:
            [held] = ib.positions
            ib.reqPositions = Mock(side_effect=[ib.positions, [held._replace(avgCost=held.avgCost + 0.001)]])

    _tick(pilot, 300)
    entry = run_pilot_rehearsal if paper else run_pilot_live
    positions, updates = ib.reqPositions, ib.reqAccountUpdates
    ib.on_qualify = final_loss
    receipt = entry(signal_date=DAY, runtime=pilot.runtime)
    ib.reqPositions, ib.reqAccountUpdates, ib.on_qualify = positions, updates, lambda: None
    assert receipt.status == "blocked" and receipt.reasons == ("PILOT_FACTS_INCOMPLETE",)
    [pending] = pilot.risk.read_state().pending
    assert (pending.order.symbol, pending.order.quantity) == ("QLD", 20)
    _tick(pilot, 300)
    ib.values["NetLiquidation"].value = "1000"
    ib.values["UnrealizedPnL"].value = "0"
    _assert_lease_refuses(pilot, lambda: entry(signal_date=DAY, runtime=pilot.runtime))
    assert pilot.risk.read_state().pending == (pending,) and len(ib.writes) == 2


def test_three_symbols_one_submission_per_call_across_restart(monkeypatch):
    pilot = _three_symbols(monkeypatch)
    grants = _count_reserves(monkeypatch)
    expected = [("GLDM", 1), ("GLDM", 1), ("QLD", 2), ("QNDX", 2)]
    for index, (symbol, size) in enumerate(expected):
        _call(pilot, 1, smoke=index == 0)
        assert len(grants) == index + 1
        [pending] = pilot.risk.read_state().pending
        assert pending.attempt_id == pilot.ib.writes[-1][1].orderRef
        contract, order = pilot.ib.writes[-1]
        assert (contract.symbol, order.totalQuantity) == (symbol, size)
        _fill_buy(pilot)
        pilot.runtime = replace(pilot.runtime, _working={})
    _call(pilot, 0)
    assert not pilot.risk.read_state().pending and len(grants) == 4
    _call(pilot, 0)
    assert pilot.risk.read_state().filled_turnover_usd == 300


@pytest.mark.parametrize("paper", [False, True])
def test_one_share_smoke_then_equal_remainder(monkeypatch, paper):
    pilot = Harness(monkeypatch, paper=paper)
    _configure(pilot, {"QLD": 0.1})
    first = _call(pilot, 1, smoke=True)
    [(contract, order)] = pilot.ib.writes
    assert (contract.symbol, order.action, order.totalQuantity, order.lmtPrice) == ("QLD", "BUY", 1, 50)
    _fill_buy(pilot)
    second = _call(pilot, 1)
    assert pilot.risk.read_state().filled_turnover_usd == 50
    assert pilot.ib.writes[-1][1].totalQuantity == 1
    attempts = pilot.risk.session.read_state()["attempts"]
    smoke, ordinary = (attempts[e.orders[0].attempt_id] for e in (first, second))
    assert smoke["intent_id"] != ordinary["intent_id"]
    assert smoke["order_sha256"] != ordinary["order_sha256"]
    _fill_buy(pilot)
    _call(pilot, 0)
    assert not pilot.risk.read_state().pending
    _call(pilot, 0)


def test_working_smoke_blocks_the_next_order_until_settlement(monkeypatch):
    pilot = _three_symbols(monkeypatch)
    _call(pilot, 1, smoke=True)
    [(contract, order)] = pilot.ib.writes
    pilot.ib.active = [Trade(contract, order, OrderStatus(status="Submitted", filled=0, remaining=1))]
    receipt = pilot.run()
    assert receipt.status == "blocked" and receipt.reasons == ("PILOT_WORKING_ORDER_OPEN",)
    assert len(pilot.ib.writes) == 1 and len(pilot.risk.read_state().pending) == 1
    _fill_buy(pilot)
    _call(pilot, 1)


def _terminal(pilot, status):
    place = pilot.ib.placeOrder

    def terminal(contract, order):
        trade = place(contract, order)
        trade.orderStatus.status = status
        return trade

    pilot.ib.placeOrder = terminal
    receipt = pilot.run()
    pilot.ib.placeOrder = place
    assert receipt.status == "unknown"
    assert receipt.reasons == ("PILOT_BROKER_ORDER_TERMINAL", "PILOT_RECONCILIATION_REQUIRED")
    assert receipt.evidence is not None
    assert receipt.evidence.orders[0].outcome == status
    _call(pilot, 0, settled=True)
    return receipt.evidence


@pytest.mark.parametrize("status", ["Cancelled", "Rejected"])
def test_ordinary_marker_skips_unfilled_symbol_after_restart(monkeypatch, status):
    pilot = _three_symbols(monkeypatch)
    _call(pilot, 1, smoke=True)
    _fill_buy(pilot)
    assert not _terminal(pilot, status).smoke
    pilot.runtime = replace(pilot.runtime, _working={})
    _call(pilot, 1)
    assert [c.symbol for c, _ in pilot.ib.writes] == ["GLDM", "GLDM", "QLD"]


def _claims(pilot):
    return [key for key in pilot.objects if "/smoke/" in key or "/execution_markers/v1/ibkr/" in key]


def test_first_sell_claims_nothing(monkeypatch):
    pilot = Harness(monkeypatch)
    pilot.initialize()
    pilot.ib.positions = [Position(pilot.ns.account_id, Stock("QLD", "SMART", "USD"), 4, 50)]
    pilot.seed_baseline(positions={"QLD": 4})
    pilot.plan = replace(pilot.plan, orders=(replace(pilot.order, side="sell", limit_price=49.99),))
    receipt = pilot.run()
    assert receipt.status == "blocked" and receipt.reasons == ("PILOT_SMOKE_REVIEW",)
    assert not _claims(pilot) and not pilot.ib.writes and not pilot.risk.read_state().pending


def test_cancelled_smoke_requires_review_after_settlement(monkeypatch):
    pilot = _three_symbols(monkeypatch)
    assert _terminal(pilot, "Cancelled").smoke
    claims = _claims(pilot)
    assert len(claims) == 2
    assert pilot.run().reasons == ("PILOT_SMOKE_REVIEW",)
    assert _claims(pilot) == claims and len(pilot.ib.writes) == 1


@pytest.mark.parametrize("fault", ["halt", "final", "marker"])
def test_smoke_claim_after_reservation_and_before_grant(monkeypatch, fault):
    from tests.test_v2_pre_submit_guard import _clear_marker

    pilot = Harness(monkeypatch)
    pilot.initialize()
    create = pilot.objects.create_text
    writes = []

    def record(key, value, content_type):
        if "/smoke/" in key or "/execution_markers/v1/ibkr/" in key:
            [reservation] = pilot.risk.read_state().pending
            assert reservation.attempt_id is None and not pilot.risk.session.read_state()["attempts"]
            writes.append(key)
            if fault == "marker" and key.endswith("/qld/smoke.json"):
                return False
        return create(key, value, content_type)

    monkeypatch.setattr(pilot.objects, "create_text", record)
    if fault == "halt":
        pilot.halt = {}
    if fault == "final":
        pilot.ib.on_qualify = lambda: pilot.control.update(stop_revision=2)
    receipt = pilot.run()
    assert receipt.status == "blocked"
    assert not pilot.ib.writes
    pilot.halt = _clear_marker()
    if fault == "halt":
        assert not writes and not pilot.risk.read_state().pending
        _call(pilot, 1, smoke=True)
        return
    account, symbol = writes
    assert account.endswith(f"/smoke/{pilot.risk.session.account_root}.json")
    assert symbol.endswith(f"/{DAY}/{DAY}/no-contract/qld/smoke.json")
    if fault == "marker":
        from tests.test_v2_pilot_requote import _tick

        assert receipt.reasons == ("PILOT_EXECUTION_CLAIM_DENIED",)
        assert pilot.risk.read_state().pending[0].attempt_id is None
        _tick(pilot, 1)
        _call(pilot, 0, settled=True)
        assert pilot.run().reasons == ("PILOT_SMOKE_REVIEW",)
        assert len(writes) == 2 and not pilot.ib.writes and not pilot.risk.read_state().pending
    else:
        assert receipt.evidence and receipt.evidence.rejected == 1 and not receipt.evidence.smoke
        assert not pilot.risk.read_state().pending
        monkeypatch.setattr(pilot.objects, "create_text", create)
        _call(pilot, 1, smoke=True)
        assert any(key.endswith("/qld/smoke/2.json") for key in _claims(pilot))


def test_claim_and_proof_survive_day_roll(monkeypatch):
    from tests.test_v2_pilot_day_roll import _harness, _next, _report, _trade
    from tests.test_v2_pre_submit_guard import _clear_marker, _healthy_observations

    pilot = _harness(monkeypatch)
    _configure(pilot, {"QLD": 0.15})
    first = _call(pilot, 1, smoke=True)
    account, marker = _claims(pilot)
    assert marker.endswith("/qld/smoke.json")
    claim = json.loads(pilot.objects[account])["metadata"]
    assert claim == dict(
        schema_version="pilot-smoke-claim.v1", signal_date=str(DAY), trade_date=str(DAY), symbol="QLD",
        side="buy", quantity=1, limit_price=50, intent_id=first.cycle_id, created_at=pilot.ib.now.isoformat(),
    )
    _fill_buy(pilot)
    # Leave the remainder for tomorrow by withholding settled cash today.
    pilot.ib.values["SettledCash"].value = "100"
    _call(pilot, 0)
    assert not pilot.risk.read_state().pending
    pilot.ib.values["SettledCash"].value = "940"
    _next(pilot, _report(pilot, shares=1, cash="950", trades=_trade(pilot, "fill-0")))
    pilot.halt = _clear_marker(pilot.ib.now)
    pilot.heartbeats = _healthy_observations(pilot.ib.now)
    roll = pilot.run()
    assert roll.status == "completed" and len(pilot.ib.writes) == 1, roll.reasons
    _call(pilot, 1)
    assert pilot.ib.writes[-1][1].totalQuantity == 2
    assert pilot.objects.versions[account] == 1
    assert [key for key in _claims(pilot) if "/smoke/" in key] == [account]


def test_loss_lock_between_calls_allows_only_a_reducing_sell(monkeypatch):
    pilot = _three_symbols(monkeypatch)
    pilot.ib.positions = [Position(pilot.ns.account_id, Stock("QLD", "SMART", "USD"), 2, 50)]
    pilot.seed_baseline(positions={"QLD": 2})
    _call(pilot, 1, smoke=True)
    _fill_buy(pilot)
    pilot.ib.values["NetLiquidation"].value = "970"
    pilot.ib.values["UnrealizedPnL"].value = "-30"
    _terminal(pilot, "Cancelled")
    assert pilot.risk.read_state().daily_latched_at
    receipt = pilot.run()
    assert receipt.status == "blocked" and "PILOT_DAILY_LOSS_LATCHED" in receipt.reasons
    assert [(c.symbol, o.action, o.totalQuantity) for c, o in pilot.ib.writes] == [
        ("GLDM", "BUY", 1), ("QLD", "SELL", 1),
    ]


def test_filled_attempt_with_a_different_intent_cannot_prove_smoke(monkeypatch):
    pilot = _three_symbols(monkeypatch)
    _call(pilot, 1, smoke=True)
    _fill_buy(pilot)
    account, _ = _claims(pilot)
    claim = json.loads(pilot.objects[account])
    claim["metadata"]["intent_id"] = "a" * 64
    pilot.objects[account] = json.dumps(claim)
    assert pilot.run().reasons == ("PILOT_SMOKE_REVIEW",)
    assert not pilot.risk.read_state().pending
    assert len(_claims(pilot)) == 2 and len(pilot.ib.writes) == 1


@pytest.mark.parametrize("bound", [False, True])
def test_smoke_needs_room_for_one_share_on_both_checks(monkeypatch, bound):
    pilot = Harness(monkeypatch)
    pilot.initialize()
    weights = {"QLD": Decimal("0.05" if bound else "0.01")}
    pilot.plan = replace(pilot.plan, frozen_targets=weights, targets=weights)
    pilot.ib.on_qualify = lambda: setattr(pilot, "quote", replace(pilot.quote, ask=50.01))
    receipt = pilot.run()
    assert receipt.reasons == ("PILOT_TARGET_MISMATCH",)
    assert bool(_claims(pilot)) is bound
    assert not pilot.ib.writes and not pilot.risk.read_state().pending


def test_metadata_alone_cannot_shrink_an_ordinary_order(monkeypatch):
    pilot = Harness(monkeypatch, smoke_complete=True)
    pilot.initialize()
    order = replace(pilot.order, quantity=1, metadata={"pilot_smoke": True})
    pilot.plan = replace(pilot.plan, orders=(order,))
    assert pilot.run().reasons == ("PILOT_TARGET_MISMATCH",)
    assert not _claims(pilot) and not pilot.ib.writes


def test_pre_v3_day_claim_blocks_execution(monkeypatch):
    from interactive_brokers_platform.application import v2_pilot_live_factory as factory

    pilot = _three_symbols(monkeypatch)
    seen = {}
    prefix = factory._PilotCycle._marker_prefix
    has = factory.PilotJournalStore.has_marker

    def record(self, signal_date):
        seen["prefix"] = prefix(self, signal_date)
        return seen["prefix"]

    monkeypatch.setattr(factory._PilotCycle, "_marker_prefix", record)
    monkeypatch.setattr(factory.PilotJournalStore, "has_marker", lambda self, key: key == seen.get("prefix") or has(self, key))
    receipt = run_pilot_live(signal_date=DAY, runtime=pilot.runtime)
    assert receipt.status == "blocked" and receipt.reasons == ("PILOT_EXECUTION_CLAIM_DENIED",)
    assert not pilot.ib.writes and not _claims(pilot)


def test_order_history_without_smoke_claim_requires_review(monkeypatch):
    pilot = _three_symbols(monkeypatch)
    _call(pilot, 1, smoke=True)
    _fill_buy(pilot)
    pilot.runtime = replace(pilot.runtime, _working={})
    root = pilot.risk.session.account_root
    [account] = [key for key in pilot.objects if key.endswith(f"/smoke/{root}.json")]
    del pilot.objects[account]
    receipt = run_pilot_live(signal_date=DAY, runtime=pilot.runtime)
    assert receipt.status == "blocked" and receipt.reasons == ("PILOT_SMOKE_REVIEW",)
    assert not pilot.risk.read_state().pending and len(pilot.ib.writes) == 1


def test_marker_scan_prefetches_each_planned_symbol_once(monkeypatch):
    from interactive_brokers_platform.application import v2_pilot_live_factory as factory

    pilot = _three_symbols(monkeypatch)
    keys = []
    read = factory.PilotJournalStore.read_marker
    monkeypatch.setattr(factory.PilotJournalStore, "read_marker", lambda self, key: keys.append(key) or read(self, key))
    _call(pilot, 1, smoke=True)
    assert [key.split("/")[-2] for key in keys if key.endswith("/1")] == ["GLDM", "QLD", "QNDX"]

@pytest.mark.parametrize("nav", [970, 940])
def test_fill_latches_loss_before_next_buy(monkeypatch, nav):
    pilot = _three_symbols(monkeypatch)
    _call(pilot, 1, smoke=True)
    _fill_buy(pilot)
    pilot.ib.values["NetLiquidation"].value = str(nav)
    pilot.ib.values["UnrealizedPnL"].value = str(nav - 1000)
    grants = _count_reserves(monkeypatch)
    receipt = pilot.run()
    assert receipt.status == "blocked" and "PILOT_DAILY_LOSS_LATCHED" in receipt.reasons
    state = pilot.risk.read_state()
    assert state.daily_latched_at and bool(state.max_loss_latched_at) == (nav == 940)
    assert not state.pending and state.filled_turnover_usd == 50
    assert not grants and len(pilot.ib.writes) == 1


@pytest.mark.parametrize("change", ["signal", "allocation"])
def test_filled_order_from_another_intent_only_settles(monkeypatch, change):
    pilot = _three_symbols(monkeypatch)
    if change == "signal":
        first = run_pilot_live(signal_date=DAY - timedelta(days=1), runtime=pilot.runtime)
        assert first.evidence and first.evidence.smoke
    else:
        _call(pilot, 1, smoke=True)
        weights = {"GLD": 0.1, "QLD": 0.1}
        pilot.runtime = replace(pilot.runtime, plan=build_pilot_planner(lambda *_: V2Weights(weights, weights, True, ())))
    _fill_buy(pilot)
    _call(pilot, 0, settled=True)
    _call(pilot, 1)


def test_cancelled_buy_does_not_consume_cash_for_smoke_remainder(monkeypatch):
    from tests import pilot_live_support as support

    prices = {"GLDM": 34.13, "IEF": 79.62, "SHY": 79.24, "SCHD": 64.50, "QLD": 50.0}
    held = {"GLDM": 4, "IEF": 1, "SHY": 7}
    cash = Decimal("229.18")
    monkeypatch.setattr(support, "PRIOR", replace(support.PRIOR, positions=held, cash_usd=cash))
    pilot = Harness(monkeypatch)
    name = "pilot-execution-limits.v1"
    limits = json.loads(pilot.docs[name])
    limits.update(allowed_symbols=list(prices), max_positions=5, max_order_notional_usd="300",
                  max_daily_turnover_usd="600")
    for pin, symbol in enumerate(prices, 130):
        limits["max_position_usd_by_symbol"][symbol] = "800"
        limits["nominal_caps"][symbol] = 0.8
        limits["product_leverage_factors"][symbol] = 2 if symbol == "QLD" else 1
        limits["execution_universe"][symbol] = dict(
            signal_symbol="GLD" if symbol == "GLDM" else symbol, con_id=pin, primary_exchange="TEST")
    pilot.docs[name] = json.dumps(limits)

    def quote(symbol):
        ask = prices[symbol]
        return replace(pilot.quote, symbol=symbol, ask=ask, bid=round(ask - 0.01, 2), trade_price=ask)

    monkeypatch.setattr(support.PilotRuntime, "open_quotes", lambda *_: nullcontext(quote))
    ib = pilot.ib
    ib.positions = [Position(pilot.ns.account_id, Stock(s, "SMART", "USD"), n, prices[s]) for s, n in held.items()]
    for tag in ("TotalCashValue", "SettledCash"):
        ib.values[tag].value = str(cash)
    _configure(pilot, {"GLD": 0.17062499999999997, "IEF": 0.07962499999999999, "SCHD": 0.195, "SHY": 0.55475})
    _call(pilot, 1, smoke=True)
    _fill_buy(pilot)
    ib.executions[0].execution.price = prices["SCHD"]
    ib.positions[-1] = ib.positions[-1]._replace(avgCost=prices["SCHD"])
    for tag in ("TotalCashValue", "SettledCash"):
        ib.values[tag].value = "164.68"
    prices["GLDM"] = 34.12
    _terminal(pilot, "Cancelled")
    _call(pilot, 1)
    assert [(c.symbol, o.action, o.totalQuantity) for c, o in ib.writes] == [
        ("SCHD", "BUY", 1), ("GLDM", "BUY", 1), ("SCHD", "BUY", 2),
    ]


def test_earlier_trade_date_fill_only_settles(monkeypatch):
    from interactive_brokers_platform.application import v2_pilot_settlement as settlement

    pilot = _three_symbols(monkeypatch)
    _call(pilot, 1, smoke=True)
    _fill_buy(pilot)
    scan_pending = settlement._scan_pending

    def earlier_order(*args):
        scan = scan_pending(*args)
        [item] = scan.bound.values()
        scan.bound[item.attempt_id] = replace(item, order=replace(item.order, trade_date=DAY - timedelta(days=1)))
        return scan

    # Normal day roll refuses pending orders. Isolate the date check on the captured reservation.
    monkeypatch.setattr(settlement, "_scan_pending", earlier_order)
    _call(pilot, 0, settled=True)


@pytest.mark.parametrize("field", [
    "attempt_id", "owner_id", "profile", "intent_id", "order_sha256", "certainty", "filled_quantity", "quantity",
])
def test_mismatched_terminal_journal_cannot_authorize_the_next_order(monkeypatch, field):
    from interactive_brokers_platform.application.v2_pilot_run_lease import PilotSession

    pilot = _three_symbols(monkeypatch)
    _call(pilot, 1, smoke=True)
    _fill_buy(pilot)
    read = PilotSession.read_state

    def after_release(session):
        journal = read(session)
        if not pilot.risk.read_state().pending:
            [attempt] = journal["attempts"].values()
            assert attempt["observation"]["status"] == "Filled"
            attempt[field] = 2 if field in ("quantity", "filled_quantity") else "unrelated"
        return journal

    monkeypatch.setattr(PilotSession, "read_state", after_release)
    _call(pilot, 0, settled=True)
