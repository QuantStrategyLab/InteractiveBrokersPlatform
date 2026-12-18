"""Replay writable IB startup before the pilot's own completed-order request."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock

from ib_insync import Execution, OrderState, OrderStatus
import pytest

from interactive_brokers_platform.entrypoints.v2_pilot_live import run_pilot_live
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests.pilot_live_support import Harness
from tests.test_v2_pilot_facts import DAY
from tests.test_v2_pilot_per_call import _call, _configure, _fill_buy
from tests.test_v2_pilot_requote import _closed, _price, _restart, _start, _tick, _working


def _reconnect(pilot, filled, status):
    _restart(pilot)
    _closed(pilot, filled, status)
    ib = pilot.ib
    wrapper = ib.wrapper
    ib.openTrades = wrapper.ib.openTrades
    [preloaded] = ib.reqCompletedOrders(False)
    assert wrapper.trades[preloaded.order.permId] is preloaded
    # connectAsync waits for all order requests before syncing executions.
    wrapper.startReq(1)
    for row in ib.executions:
        wrapper.execDetails(1, row.contract, Execution(**vars(row.execution)))
    wrapper.execDetailsEnd(1)
    assert len(preloaded.fills) == len(ib.executions)
    assert preloaded.orderStatus.filled == preloaded.orderStatus.permId == 0
    return preloaded


def test_reconnect_full_smoke_fill_allows_the_first_ordinary_child(monkeypatch):
    pilot = _start(monkeypatch, smoke=True)
    [smoke] = pilot.risk.read_state().pending
    _fill_buy(pilot)
    _reconnect(pilot, 1, "Filled")
    _call(pilot, 1)
    attempt = pilot.risk.session.read_state()["attempts"][smoke.attempt_id]
    assert attempt["certainty"] == "TERMINAL" and attempt["filled_quantity"] == 1
    state = pilot.risk.read_state()
    assert state.filled_turnover_usd == 10 and not state.review_required and state.last_gap_at is None
    [child] = state.pending
    assert child.attempt_id == pilot.ib.writes[-1][1].orderRef != smoke.attempt_id


def test_reconnect_zero_fill_service_cancel_allows_requote(monkeypatch):
    pilot = _start(monkeypatch)
    [item] = pilot.risk.read_state().pending
    _tick(pilot, 300)
    _restart(pilot)
    _working(pilot)
    assert _call(pilot, 0).alerts == ("PILOT_REQUOTE_PENDING",)
    [cancel] = pilot.ib.cancels
    assert cancel.orderRef == item.attempt_id
    _reconnect(pilot, 0, "Cancelled")
    _call(pilot, 0, settled=True)
    state = pilot.risk.read_state()
    assert not state.fills and not state.review_required and state.last_gap_at is None
    _restart(pilot)
    _price(pilot, 9)
    _call(pilot, 1)
    order = pilot.ib.writes[-1][1]
    assert order.orderRef != item.attempt_id and order.lmtPrice == 9
    assert len(pilot.ib.cancels) == 1


def test_reconnect_partial_cancel_without_native_average_keeps_reservation(monkeypatch):
    pilot = _start(monkeypatch)
    [item] = pilot.risk.read_state().pending
    _fill_buy(pilot, 3)
    _reconnect(pilot, 3, "ApiCancelled")
    assert pilot.run().status == "blocked"
    state = pilot.risk.read_state()
    assert state.pending == (item,) and not state.review_required and state.last_gap_at is None
    assert len(pilot.ib.writes) == 1


@pytest.mark.parametrize("fault", ["price", "status", "zero_status", "preloaded_quantity", "reported_quantity"])
def test_reconnect_never_bypasses_conflicting_evidence(monkeypatch, fault):
    pilot = _start(monkeypatch, smoke=True)
    [item] = pilot.risk.read_state().pending
    _fill_buy(pilot)
    preloaded = _reconnect(pilot, 2 if fault == "reported_quantity" else 1, "Filled")
    contract, order = pilot.ib.writes[0]
    wrapper = pilot.ib.wrapper
    if fault == "preloaded_quantity":
        preloaded.order.filledQuantity = 0
    elif fault in ("price", "status", "zero_status"):
        wrapper.openOrder(order.orderId, contract, order, OrderState(status="Filled"))
        if fault == "price":
            wrapper.orderStatus(order.orderId, "Filled", 1, 0, 9, order.permId, 0, 9, order.clientId, "")
        elif fault == "status":
            wrapper.orderStatus(order.orderId, "Cancelled", 1, 0, 10, order.permId, 0, 10, order.clientId, "")
    assert pilot.run().status == "blocked"
    state = pilot.risk.read_state()
    assert state.pending == (item,) and state.review_required and state.last_gap_at is not None
    assert len(pilot.ib.writes) == 1


def test_cached_fill_missing_from_refresh_keeps_reservation(monkeypatch):
    pilot = _start(monkeypatch, smoke=True)
    [item] = pilot.risk.read_state().pending
    _fill_buy(pilot)
    _reconnect(pilot, 1, "Filled")
    pilot.ib.reqCompletedOrders = Mock(return_value=[])
    assert pilot.run().status == "blocked"
    pilot.ib.reqCompletedOrders.assert_called_once_with(apiOnly=False)
    assert pilot.risk.read_state().pending == (item,)
    assert len(pilot.ib.writes) == 1


@pytest.mark.parametrize("paper", [True, False], ids=["paper", "live"])
@pytest.mark.parametrize("status,late_price,fresh", [
    pytest.param("Cancelled", False, False, id="cancelled-empty"),
    pytest.param("Cancelled", False, True, id="cancelled-completed"),
    pytest.param("Filled", True, False, id="late-price-empty"),
    pytest.param("Filled", True, True, id="late-price-completed"),
    pytest.param("Filled", False, False, id="matching-empty"),
])
def test_reconnect_checks_native_status_after_refresh(monkeypatch, paper, status, late_price, fresh):
    pilot = Harness(monkeypatch, paper=paper)
    pilot.runtime = replace(pilot.runtime, max_observation_gap=timedelta(seconds=420))
    _configure(pilot, {"QLD": 0.1})
    _call(pilot, 1, smoke=True)
    [item] = pilot.risk.read_state().pending
    _tick(pilot, 299)
    _restart(pilot)
    _fill_buy(pilot)
    _closed(pilot, 1, "Filled")
    ib = pilot.ib
    contract, order = ib.writes[0]
    assert (order.totalQuantity, order.lmtPrice) == (1, 50)
    wrapper = ib.wrapper
    ib.openTrades = wrapper.ib.openTrades
    wrapper.openOrder(order.orderId, contract, order, OrderState(status="Submitted"))
    wrapper.orderStatus(order.orderId, "Submitted", 0, 1, 0, order.permId, 0, 0, order.clientId, "")
    wrapper.ib.client.reqCompletedOrders = lambda apiOnly: wrapper.completedOrdersEnd()
    assert wrapper.ib.reqCompletedOrders(False) == []
    wrapper.startReq(1)
    [row] = ib.executions
    wrapper.execDetails(1, contract, Execution(**vars(row.execution)))
    wrapper.execDetailsEnd(1)
    wrapper.orderStatus(order.orderId, status, 1, 0, 50, order.permId, 0, 50, order.clientId, "")
    [trade] = ib.trades()
    assert trade.orderStatus.avgFillPrice == 50 and not ib.openTrades()
    completed = ib.reqCompletedOrders

    def refresh(apiOnly):
        if late_price:
            wrapper.orderStatus(order.orderId, "Filled", 1, 0, 49.99, order.permId, 0, 49.99, order.clientId, "")
        return completed(apiOnly) if fresh else []

    ib.reqCompletedOrders = Mock(side_effect=refresh)
    entry = run_pilot_rehearsal if paper else run_pilot_live
    result = entry(signal_date=DAY, runtime=pilot.runtime)
    ib.reqCompletedOrders.assert_called_once_with(apiOnly=False)
    assert trade.orderStatus.avgFillPrice == (49.99 if late_price else 50)
    attempt = pilot.risk.session.read_state()["attempts"][item.attempt_id]
    if status == "Cancelled" or late_price:
        assert result.status == "blocked" and attempt["certainty"] == "KNOWN_PENDING"
        assert pilot.risk.read_state().pending == (item,) and len(ib.writes) == 1
    else:
        assert result.status == "completed" and attempt["observation"]["status"] == "Filled"
        assert pilot.risk.read_state().filled_turnover_usd == 50 and len(ib.writes) == 2


def _direct_fill(monkeypatch, paper, first):
    pilot = Harness(monkeypatch, paper=paper, smoke_complete=True)
    _price(pilot, 10)
    _configure(pilot, {"QLD": 0.03})
    place = pilot.ib.placeOrder
    gross = Decimal(first) + 20

    def filled(contract, order):
        trade = place(contract, order)
        _fill_buy(pilot)
        trade.fills = pilot.ib.executions
        trade.fills[0].execution.price = float(first)
        pilot.ib.values["TotalCashValue"].value = str(1000 - gross)
        trade.orderStatus = OrderStatus(status="Filled", filled=3, avgFillPrice=float(gross / 3))
        return trade

    pilot.ib.placeOrder = filled
    _call(pilot, 1)
    [item] = pilot.risk.read_state().pending
    attempt = pilot.risk.session.read_state()["attempts"][item.attempt_id]
    assert attempt["certainty"] == "TERMINAL" and "pilot_resolution" not in attempt
    return pilot, item, gross


@pytest.mark.parametrize("paper", [True, False], ids=["paper", "live"])
@pytest.mark.parametrize("first", ["9.99", "10"])
def test_direct_fill_reconnect_preserves_exact_turnover_once(monkeypatch, paper, first):
    pilot, item, gross = _direct_fill(monkeypatch, paper, first)
    _reconnect(pilot, 3, "Filled")
    [settled] = _call(pilot, 0).settlements
    assert settled.attempt_id == item.attempt_id
    assert not _call(pilot, 0).settlements
    state = pilot.risk.read_state()
    assert not state.pending and not state.review_required and state.filled_turnover_usd == gross
    assert len(pilot.ib.writes) == 1


@pytest.mark.parametrize("paper", [True, False], ids=["paper", "live"])
@pytest.mark.parametrize("changed", [Decimal("29.98"), Decimal("29.989999999999998")])
def test_changed_execution_total_keeps_exact_disputed_turnover(monkeypatch, paper, changed):
    # The second conflicting total has the very same float average as the original fill.
    pilot, item, gross = _direct_fill(monkeypatch, paper, "9.99")
    pilot.ib.executions[0].execution.price = float(changed - 20)
    pilot.ib.values["TotalCashValue"].value = str(1000 - changed)
    _reconnect(pilot, 3, "Filled")
    entry = run_pilot_rehearsal if paper else run_pilot_live
    receipt = entry(signal_date=DAY, runtime=pilot.runtime)
    assert receipt.status == "blocked" and not receipt.reconciled
    state = pilot.risk.read_state()
    assert state.pending == (item,) and len(pilot.ib.writes) == 1
    assert state.filled_turnover_usd == gross


@pytest.mark.parametrize("paper", [True, False], ids=["paper", "live"])
def test_working_fill_uses_exact_total_with_completed_order_and_callback(monkeypatch, paper):
    pilot = Harness(monkeypatch, paper=paper, smoke_complete=True)
    _price(pilot, 10)
    _configure(pilot, {"QLD": 0.03})
    _call(pilot, 1)
    _fill_buy(pilot)
    pilot.ib.executions[0].execution.price = 9.99
    pilot.ib.values["TotalCashValue"].value = "970.01"
    _restart(pilot)
    _closed(pilot, 3, "Filled", callback=True)
    [trade] = pilot.ib.trades()
    trade.orderStatus.avgFillPrice = float(Decimal("29.99") / 3)
    [settled] = _call(pilot, 0).settlements
    attempt = pilot.risk.session.read_state()["attempts"][settled.attempt_id]
    assert Decimal(attempt["pilot_resolution"]["filled_notional_usd"]) == Decimal("29.99")
    assert not pilot.risk.read_state().pending
