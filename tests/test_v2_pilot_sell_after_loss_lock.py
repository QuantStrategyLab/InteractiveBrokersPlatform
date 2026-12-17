"""After a daily or cumulative loss lock only a reducing sell may be submitted; buys and other stops still refuse."""

from dataclasses import replace
from decimal import Decimal
import json

import pytest
from ib_insync import Position, Stock
from quant_platform_kit.common.models import OrderIntent

from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected

from interactive_brokers_platform.application.v2_pilot_live_factory import PilotPlan, build_pilot_cycle
from interactive_brokers_platform.application.v2_pilot_settlement import _grant_gate
from tests.pilot_live_support import Harness
from tests.test_v2_pre_submit_guard import PILOT_ACCOUNT

LOCKS = {
    "daily": ("970", "-30", {"PILOT_DAILY_LOSS_LATCHED"}),
    "cumulative": ("940", "-60", {"MAX_LOSS_REACHED", "PILOT_DAILY_LOSS_LATCHED"}),
}


@pytest.fixture
def live(monkeypatch):
    fixture = Harness(monkeypatch, smoke_complete=True)
    fixture.initialize()
    return fixture


def _sell(quantity=2):
    return OrderIntent("QLD", "sell", quantity, "limit", 50, "DAY", PILOT_ACCOUNT)


def _books(live, nav, held):
    """NAV = cash + shares at cost, and the baseline already holds the shares: no evidence stop is raised."""
    cash = Decimal(nav - 50 * held)
    for tag, value in (("TotalCashValue", cash), ("SettledCash", cash - 10)):
        live.ib.values[tag].value = str(value)
    live.ib.values["NetLiquidation"].value = str(nav)
    live.seed_baseline(cash_usd=cash, positions={"QLD": held} if held else {})


def _hold(live, quantity, *orders):
    live.ib.positions = [Position(PILOT_ACCOUNT, Stock("QLD", "SMART", "USD"), quantity, 50)]
    live.held = quantity
    _books(live, 1000, quantity)
    weights = {"QLD": Decimal("0.1")}
    live.plan = PilotPlan(weights, weights, True, (), orders)


def _lock(live, kind):
    net, realized, _ = LOCKS[kind]
    _books(live, int(net), getattr(live, "held", 0))
    live.ib.values["RealizedPnL"].value = realized


def _actions(live):
    return [order.action for _, order in live.ib.writes]


@pytest.mark.parametrize("kind", LOCKS)
def test_reducing_sell_is_submitted_after_loss_lock(live, kind):
    _hold(live, 3, _sell())
    _lock(live, kind)
    receipt = live.run()
    assert receipt.status == "completed", receipt.reasons
    assert _actions(live) == ["SELL"]
    state = live.risk.read_state()
    assert state.daily_latched_at and bool(state.max_loss_latched_at) == (kind == "cumulative")


@pytest.mark.parametrize("kind", LOCKS)
@pytest.mark.parametrize("buy_first", [True, False])
def test_lock_day_with_sells_and_buys_executes_only_the_sells(live, kind, buy_first):
    buy = replace(live.order, quantity=1)
    _hold(live, 3, *((buy, _sell()) if buy_first else (_sell(), buy)))
    _lock(live, kind)
    receipt = live.run()
    assert _actions(live) == ["SELL"]
    assert receipt.status == "completed" and not receipt.reasons
    assert live.risk.read_state().daily_latched_at


def test_unlocked_plan_submits_buy_first_and_stops_while_it_is_working(monkeypatch):
    from ib_insync import OrderStatus, Trade

    live = Harness(monkeypatch, smoke_complete=True)
    limits = json.loads(live.docs["pilot-execution-limits.v1"])
    limits["allowed_symbols"].append("QNDX")
    limits["max_position_usd_by_symbol"]["QNDX"] = "300"
    limits["nominal_caps"]["QNDX"] = 0.3
    limits["product_leverage_factors"]["QNDX"] = 1
    limits["execution_universe"]["QNDX"] = dict(signal_symbol="QQQ", con_id=124, primary_exchange="TEST")
    limits["max_positions"] = 2
    live.docs["pilot-execution-limits.v1"] = json.dumps(limits)
    live.initialize()
    live.runtime = replace(live.runtime, read_order_keys=lambda: {
        (21, 1, 7): p.order.order_key for p in live.risk.read_state().pending})
    _hold(live, 4, replace(live.order, symbol="QNDX", quantity=1), _sell())
    weights = {"QLD": Decimal("0.11"), "QNDX": Decimal("0.06")}
    live.plan = replace(live.plan, frozen_targets=weights, targets=weights)
    place = live.ib.placeOrder

    def working(contract, order):
        placed = place(contract, order)
        order.permId = 21
        status = OrderStatus(status="Submitted", filled=0, remaining=order.totalQuantity)
        live.ib.active = [Trade(contract, order, status)]
        return placed

    live.ib.placeOrder = working
    receipt = live.run()
    assert receipt.status == "completed" and not receipt.reasons
    blocked = live.run()
    assert blocked.status == "blocked" and blocked.reasons == ("PILOT_WORKING_ORDER_OPEN",)
    assert [(o.action, c.symbol, o.totalQuantity) for c, o in live.ib.writes] == [("BUY", "QNDX", 1)]


@pytest.mark.parametrize("kind", LOCKS)
def test_buy_is_still_refused_after_loss_lock(live, kind):
    _hold(live, 0, replace(live.order, quantity=1))
    _lock(live, kind)
    receipt = live.run()
    assert receipt.status == "blocked" and LOCKS[kind][2] <= set(receipt.reasons)
    assert not live.ib.writes and not live.risk.read_state().pending


@pytest.mark.parametrize("kind", [None, "daily"])
def test_evidence_stop_still_refuses_sells(live, kind):
    _hold(live, 3, _sell())
    if kind:
        _lock(live, kind)
    live.ib.values["TotalCashValue"].value = "1"
    receipt = live.run()
    assert receipt.status == "blocked" and "PILOT_LOSS_EVIDENCE_STOP" in receipt.reasons
    assert not live.ib.writes and not live.risk.read_state().pending


@pytest.mark.parametrize("quantity,held", [(1, 0), (4, 3)])
def test_gate_refuses_a_sell_beyond_sellable_after_loss_lock(live, quantity, held):
    _hold(live, held)
    _lock(live, "daily")
    live.run()
    facts = build_pilot_cycle(live.runtime).snapshot().risk
    with pytest.raises(PilotCapRejected) as refused:
        _grant_gate(live.risk, released=False, orders="matched", order=_sell(quantity), facts=facts)
    assert "PILOT_DAILY_LOSS_LATCHED" in refused.value.reasons


def test_gate_lets_a_reducing_sell_through_only_for_the_loss_locks(live):
    _hold(live, 3)
    _lock(live, "cumulative")
    live.run()
    facts = build_pilot_cycle(live.runtime).snapshot().risk
    _grant_gate(live.risk, released=False, orders="matched", order=_sell(2), facts=facts)
    with pytest.raises(PilotCapRejected):
        _grant_gate(live.risk, released=False, orders="matched", order=replace(_sell(2), side="buy"), facts=facts)


def test_two_sells_cannot_oversell_after_loss_lock(live):
    _hold(live, 3, _sell(), _sell())
    _lock(live, "daily")
    receipt = live.run()
    assert receipt.status == "completed" and not receipt.reasons
    assert _actions(live) == ["SELL"]
    [pending] = live.risk.read_state().pending
    assert pending.order.quantity == 2


def _sell_book(live, item, filled):
    """The broker's view after the lock-day sell filled (or was cancelled): positions, executions, completed order."""
    from ib_insync import LimitOrder, OrderStatus, Trade

    from tests.test_v2_pilot_facts import fill

    live.runtime = replace(live.runtime, read_order_keys=lambda: {(21, 1, 7): item.order.order_key})
    live.plan = replace(live.plan, orders=())
    ib = live.ib
    ib.executions = [fill(eid=f"sell-{i}", price=50, side="SLD", fee=0) for i in range(filled)]
    for row in ib.executions:
        row.execution.acctNumber, row.execution.orderRef = PILOT_ACCOUNT, item.attempt_id
        row.execution.permId, row.execution.clientId = 21, 1
    held = live.held - filled
    ib.positions = [Position(PILOT_ACCOUNT, Stock("QLD", "SMART", "USD"), held, 50)] if held else []
    cash = Decimal(int(ib.values["NetLiquidation"].value) - 50 * held)
    ib.values["TotalCashValue"].value = str(cash)
    ib.values["SettledCash"].value = str(cash - 10)
    ib.active = []
    status = "Filled" if filled == 2 else "Cancelled"
    order = LimitOrder("SELL", 2, 50, account=PILOT_ACCOUNT, permId=21, orderRef=item.attempt_id,
                       filledQuantity=filled, tif="DAY")
    completed = Trade(Stock("QLD", "SMART", "USD"), order, OrderStatus(status=status))
    callback = OrderStatus(orderId=7, clientId=1, permId=21, status=status, filled=filled,
                           remaining=2 - filled, avgFillPrice=50 if filled else 0)
    ib.reqCompletedOrders = lambda apiOnly: [completed]
    contract, submitted = ib.writes[0]
    ib.trades = lambda: [Trade(contract, submitted, callback)]


@pytest.mark.parametrize("kind", LOCKS)
@pytest.mark.parametrize("filled", [2, 0])
def test_lock_day_sell_fills_settles_and_releases_its_reservation(live, kind, filled):
    _hold(live, 3, _sell())
    _lock(live, kind)
    assert live.run().status == "completed"
    [item] = live.risk.read_state().pending
    _sell_book(live, item, filled)
    receipt = live.run()
    assert receipt.status == "completed", receipt.reasons
    state = live.risk.read_state()
    assert not state.pending and state.daily_latched_at and len(live.ib.writes) == 1
    assert state.filled_turnover_usd == 50 * filled
    assert bool(state.max_loss_latched_at) == (kind == "cumulative")
