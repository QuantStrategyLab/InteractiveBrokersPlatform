"""Replay writable IB startup before the pilot's own completed-order request."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
from unittest.mock import Mock

from ib_insync import IB, Execution, OrderState, OrderStatus, Trade
import pytest

from interactive_brokers_platform.application.v2_pilot_live_orders import _ack_totals
from interactive_brokers_platform.entrypoints.v2_pilot_live import run_pilot_live
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests.pilot_live_support import Harness
from tests.test_v2_pilot_commission_wait import _publish_fuse, _sleeper, fuse
from tests.test_v2_pilot_facts import DAY
from tests.test_v2_pilot_per_call import _call, _configure, _count_reserves, _fill_buy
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


@pytest.mark.parametrize("reported", [2, 3, 4])
def test_reconnect_partial_cancel_requires_exact_quantity(monkeypatch, reported):
    pilot = _start(monkeypatch)
    [item] = pilot.risk.read_state().pending
    _fill_buy(pilot, 3)
    pilot.ib.executions[0].execution.price = 9.99
    pilot.ib.values["TotalCashValue"].value = "970.01"
    pilot.ib.values["SettledCash"].value = "960.01"
    _reconnect(pilot, reported, "ApiCancelled")
    result = pilot.run()
    state = pilot.risk.read_state()
    if reported == 3:
        assert result.status == "completed" and not state.pending
        attempt = pilot.risk.session.read_state()["attempts"][item.attempt_id]
        assert state.filled_turnover_usd == Decimal("29.99")
        assert attempt["observation"]["average_fill_price"] == float(Decimal("29.99") / 3)
    else:
        assert result.status == "blocked" and state.pending == (item,)
    assert not state.review_required and state.last_gap_at is None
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


def _install_status_refresh(ib, status, late_price, fresh):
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
        if status == "Cancelled":
            # A refresh can overwrite an earlier conflicting status on the same SDK object.
            wrapper.orderStatus(order.orderId, "Filled", 1, 0, 50, order.permId, 0, 50, order.clientId, "")
        if late_price:
            wrapper.orderStatus(order.orderId, "Filled", 1, 0, 49.99, order.permId, 0, 49.99, order.clientId, "")
        return completed(apiOnly) if fresh else []

    ib.reqCompletedOrders = Mock(side_effect=refresh)
    return trade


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
    trade = _install_status_refresh(ib, status, late_price, fresh)
    entry = run_pilot_rehearsal if paper else run_pilot_live
    result = entry(signal_date=DAY, runtime=pilot.runtime)
    if status == "Cancelled":
        ib.reqCompletedOrders.assert_not_called()
    else:
        ib.reqCompletedOrders.assert_called_once_with(apiOnly=False)
    assert trade.orderStatus.avgFillPrice == (49.99 if late_price else 50)
    attempt = pilot.risk.session.read_state()["attempts"][item.attempt_id]
    if status == "Cancelled" or late_price:
        assert result.status == "blocked" and attempt["certainty"] == "KNOWN_PENDING"
        assert pilot.risk.read_state().pending == (item,) and len(ib.writes) == 1
    else:
        assert result.status == "completed" and attempt["observation"]["status"] == "Filled"
        assert pilot.risk.read_state().filled_turnover_usd == 50 and len(ib.writes) == 2


def test_ack_totals_count_identical_reports_once_and_reject_conflicting_duplicates():
    first = Execution(execId="A", shares=1, price=14.99)
    second = Execution(execId="B", shares=2, price=15)
    assert _ack_totals([first, second, replace(first)]) == {
        "execution_ids": ["A", "B"],
        "executions": {"A": {"quantity": "1", "price": "14.99"}, "B": {"quantity": "2", "price": "15"}},
        "filled_quantity": "3", "filled_notional_usd": "44.99",
    }
    with pytest.raises(ValueError, match="PILOT_RECONCILIATION_REQUIRED"):
        _ack_totals([first, second, replace(second, shares=3)])


def _direct_fill(monkeypatch, paper, first, *, price=10, quantities=(1, 1, 1), ack_count=None, target=0.03, smoke=False):
    pilot = Harness(monkeypatch, paper=paper, smoke_complete=not smoke)
    _price(pilot, price)
    _configure(pilot, {"QLD": target})
    place = pilot.ib.placeOrder
    quantity = sum(quantities)
    gross = Decimal(first) * quantities[0] + price * sum(quantities[1:])

    def filled(contract, order):
        trade = place(contract, order)
        assert order.totalQuantity == quantity
        _fill_buy(pilot)
        pilot.ib.executions = pilot.ib.executions[:len(quantities)]
        for row, shares in zip(pilot.ib.executions, quantities, strict=True):
            row.execution.shares = shares
        pilot.ib.executions[0].execution.price = float(first)
        trade.fills = pilot.ib.executions[:ack_count]
        pilot.ib.values["TotalCashValue"].value = str(1000 - gross)
        trade.orderStatus = OrderStatus(status="Filled", filled=quantity, avgFillPrice=float(gross / quantity))
        return trade

    pilot.ib.placeOrder = filled
    _call(pilot, 1, smoke=smoke)
    [item] = pilot.risk.read_state().pending
    attempt = pilot.risk.session.read_state()["attempts"][item.attempt_id]
    assert attempt["certainty"] == "TERMINAL" and "pilot_resolution" not in attempt
    return pilot, item, gross


@pytest.mark.parametrize("paper", [True, False], ids=["paper", "live"])
@pytest.mark.parametrize("first", ["9.99", "10"])
@pytest.mark.parametrize("ack_count", [None, 0, 1])
def test_direct_fill_reconnect_preserves_exact_turnover_once(monkeypatch, paper, first, ack_count):
    pilot, item, gross = _direct_fill(monkeypatch, paper, first, ack_count=ack_count)
    pilot.ib.executions.reverse()
    _reconnect(pilot, 3, "Filled")
    [settled] = _call(pilot, 0).settlements
    assert settled.attempt_id == item.attempt_id
    assert not _call(pilot, 0).settlements
    state = pilot.risk.read_state()
    assert not state.pending and not state.review_required and state.filled_turnover_usd == gross
    assert len(pilot.ib.writes) == 1


def _assert_disputed(pilot, item, receipt, grants):
    assert receipt.status == "blocked" and "PILOT_RECONCILIATION_REQUIRED" in receipt.reasons
    assert not receipt.evidence.settlements and not grants and len(pilot.ib.writes) == 1
    assert receipt.evidence.reserved == receipt.evidence.place_calls == 0
    state = pilot.risk.read_state()
    assert state.pending == (item,) and state.review_required


@pytest.mark.parametrize("paper", [True, False], ids=["paper", "live"])
@pytest.mark.parametrize("late", [False, True])
def test_equal_gross_quantity_swap_keeps_reservation(monkeypatch, paper, late):
    pilot, item, _ = _direct_fill(monkeypatch, paper, "14.99", price=15, quantities=(1, 2, 3), target=0.18)
    grants = _count_reserves(monkeypatch)
    entry = run_pilot_rehearsal if paper else run_pilot_live
    _, second, third = pilot.ib.executions
    if late:
        _reconnect(pilot, 6, "Filled")
        third.commissionReport.execId = ""
        sleeps = _sleeper(pilot)
        assert entry(signal_date=DAY, runtime=pilot.runtime).status == "blocked"
        assert sleeps == [30, 30] and pilot.risk.read_state().loss_evidence_stopped_at
        third.commissionReport.execId = third.execution.execId
    second.execution.shares, third.execution.shares = 3, 2
    _reconnect(pilot, 6, "Filled")
    if late:
        pilot.runtime.fuse.spec_digest = "a" * 64
        pilot.runtime.fuse.producer_version = fuse.PRODUCER_VERSION
        assert _publish_fuse(pilot) == "L1"
    _assert_disputed(pilot, item, entry(signal_date=DAY, runtime=pilot.runtime), grants)


@pytest.mark.parametrize("paper", [True, False], ids=["paper", "live"])
def test_reordering_unequal_fills_settles_once(monkeypatch, paper):
    pilot, item, _ = _direct_fill(monkeypatch, paper, "14.99", price=15, quantities=(1, 2, 3), target=0.09)
    pilot.ib.executions.reverse()
    _reconnect(pilot, 6, "Filled")
    [settled] = _call(pilot, 0).settlements
    assert settled.attempt_id == item.attempt_id and not _call(pilot, 0).settlements
    assert pilot.risk.read_state().filled_turnover_usd == Decimal("89.99")


@pytest.mark.parametrize("paper", [True, False], ids=["paper", "live"])
def test_partial_ack_rejects_equal_gross_price_swap(monkeypatch, paper):
    pilot, item, _ = _direct_fill(monkeypatch, paper, "9.99", ack_count=2)
    grants = _count_reserves(monkeypatch)
    first, second, _ = pilot.ib.executions
    first.execution.price, second.execution.price = 10, 9.99
    _reconnect(pilot, 3, "Filled")
    entry = run_pilot_rehearsal if paper else run_pilot_live
    _assert_disputed(pilot, item, entry(signal_date=DAY, runtime=pilot.runtime), grants)


@pytest.mark.parametrize("paper", [True, False], ids=["paper", "live"])
@pytest.mark.parametrize("ack_count", [0, 1])
def test_incomplete_execution_evidence_retains_only_exact_turnover(monkeypatch, paper, ack_count):
    pilot, item, _ = _direct_fill(monkeypatch, paper, "9.99", ack_count=ack_count)
    grants = _count_reserves(monkeypatch)
    pilot.ib.executions.pop()
    pilot.ib.positions[0] = pilot.ib.positions[0]._replace(position=2)
    pilot.ib.values["TotalCashValue"].value = "980.01"
    _reconnect(pilot, 3, "Filled")
    entry = run_pilot_rehearsal if paper else run_pilot_live
    _assert_disputed(pilot, item, entry(signal_date=DAY, runtime=pilot.runtime), grants)
    assert pilot.risk.read_state().filled_turnover_usd == Decimal("19.99")


def _legacy_ack(pilot):
    key = next(k for k in pilot.objects if k.endswith("/pilot_ack.json"))
    marker = json.loads(pilot.objects[key])
    for field in ("executions", "filled_quantity", "filled_notional_usd"):
        del marker["metadata"][field]
    pilot.objects[key] = json.dumps(marker)


@pytest.mark.parametrize("paper", [True, False], ids=["paper", "live"])
@pytest.mark.parametrize("first", ["9.99", "10"])
def test_legacy_ack_still_requires_exact_average_round_trip(monkeypatch, paper, first):
    pilot, item, _ = _direct_fill(monkeypatch, paper, first)
    _legacy_ack(pilot)
    grants = _count_reserves(monkeypatch)
    _reconnect(pilot, 3, "Filled")
    if first == "10":
        [settled] = _call(pilot, 0).settlements
        assert settled.attempt_id == item.attempt_id and not pilot.risk.read_state().pending
    else:
        entry = run_pilot_rehearsal if paper else run_pilot_live
        _assert_disputed(pilot, item, entry(signal_date=DAY, runtime=pilot.runtime), grants)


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
@pytest.mark.parametrize("legacy", [False, True])
def test_working_fill_uses_exact_total_with_completed_order_and_callback(monkeypatch, paper, legacy):
    pilot = Harness(monkeypatch, paper=paper, smoke_complete=True)
    _price(pilot, 10)
    _configure(pilot, {"QLD": 0.03})
    _call(pilot, 1)
    if legacy:
        _legacy_ack(pilot)
    _fill_buy(pilot)
    pilot.ib.executions[0].execution.price = 9.99
    pilot.ib.values["TotalCashValue"].value = "970.01"
    _restart(pilot)
    _closed(pilot, 3, "Filled", callback=True)
    [trade] = pilot.ib.trades()
    trade.orderStatus.avgFillPrice = float(Decimal("29.99") / 3)
    if legacy:
        [item] = pilot.risk.read_state().pending
        entry = run_pilot_rehearsal if paper else run_pilot_live
        grants = _count_reserves(monkeypatch)
        _assert_disputed(pilot, item, entry(signal_date=DAY, runtime=pilot.runtime), grants)
        return
    [settled] = _call(pilot, 0).settlements
    attempt = pilot.risk.session.read_state()["attempts"][settled.attempt_id]
    assert Decimal(attempt["pilot_resolution"]["filled_notional_usd"]) == Decimal("29.99")
    assert not pilot.risk.read_state().pending


@pytest.mark.parametrize("paper", [True, False], ids=["paper", "live"])
@pytest.mark.parametrize("fault", ["cancelled", "status", "cache", "refresh", "callback_price", "none"])
def test_direct_smoke_ack_checks_reconnect_before_next_buy(monkeypatch, paper, fault):
    pilot, item, _ = _direct_fill(monkeypatch, paper, "50", price=50, quantities=(1,), target=0.1, smoke=True)
    grants = _count_reserves(monkeypatch)
    status = "Cancelled" if fault in ("cancelled", "status") else "Filled"
    cached = _reconnect(pilot, 0 if fault in ("cancelled", "refresh") else 1, status)
    if fault == "none":
        [settled] = _call(pilot, 1).settlements
        assert settled.attempt_id == item.attempt_id and len(grants) == 1
        [child] = pilot.risk.read_state().pending
        assert child.attempt_id != item.attempt_id
        assert pilot.risk.read_state().filled_turnover_usd == 50
        return
    if fault == "cache":
        cached.order.filledQuantity = 0
    elif fault == "refresh":
        cached.order.filledQuantity = 1
    elif fault == "callback_price":
        contract, order = pilot.ib.writes[0]
        wrapper = pilot.ib.wrapper
        wrapper.openOrder(order.orderId, contract, order, OrderState(status="Filled"))
        wrapper.orderStatus(order.orderId, "Filled", 1, 0, 49, order.permId, 0, 49, order.clientId, "")
    entry = run_pilot_rehearsal if paper else run_pilot_live
    _assert_disputed(pilot, item, entry(signal_date=DAY, runtime=pilot.runtime), grants)
    assert pilot.risk.read_state().last_gap_at is not None


@pytest.mark.parametrize("paper", [True, False], ids=["paper", "live"])
@pytest.mark.parametrize("loss", [False, True])
def test_direct_six_share_ack_disputes_five_share_completion(monkeypatch, paper, loss):
    pilot, item, _ = _direct_fill(monkeypatch, paper, "14.99", price=15, quantities=(1, 2, 3), target=0.18)
    grants = _count_reserves(monkeypatch)
    _reconnect(pilot, 5, "Filled")
    if loss:
        pilot.ib.values["NetLiquidation"].value = "940"
        pilot.ib.values["UnrealizedPnL"].value = "-60"
    entry = run_pilot_rehearsal if paper else run_pilot_live
    _assert_disputed(pilot, item, entry(signal_date=DAY, runtime=pilot.runtime), grants)
    state = pilot.risk.read_state()
    assert bool(state.daily_latched_at) == bool(state.max_loss_latched_at) == loss


@pytest.mark.parametrize("paper", [True, False], ids=["paper", "live"])
@pytest.mark.parametrize("reported", [0, 5])
def test_incomplete_filled_ack_cannot_be_upgraded_to_six_shares(monkeypatch, paper, reported):
    pilot = Harness(monkeypatch, paper=paper, smoke_complete=True)
    _price(pilot, 15)
    _configure(pilot, {"QLD": 0.18})
    place = pilot.ib.placeOrder

    def incomplete(contract, order):
        trade = place(contract, order)
        assert order.totalQuantity == 6
        _fill_buy(pilot)
        trade.fills = pilot.ib.executions[:reported]
        trade.orderStatus = OrderStatus(status="Filled", filled=reported, remaining=6 - reported, avgFillPrice=15)
        return trade

    pilot.ib.placeOrder = incomplete
    entry = run_pilot_rehearsal if paper else run_pilot_live
    assert entry(signal_date=DAY, runtime=pilot.runtime).status == "unknown"
    [item] = pilot.risk.read_state().pending
    grants = _count_reserves(monkeypatch)
    _restart(pilot)
    _closed(pilot, 6, "Filled", callback=True)
    _assert_disputed(pilot, item, entry(signal_date=DAY, runtime=pilot.runtime), grants)
    assert pilot.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "UNKNOWN"


@pytest.mark.parametrize("reported", [0, 3])
@pytest.mark.parametrize("delivery", ["both", "refresh", "session"])
def test_cancel_and_inflight_execution(monkeypatch, reported, delivery):
    pilot = _start(monkeypatch)
    _tick(pilot, 301)
    _call(pilot, 0)
    assert len(pilot.ib.cancels) == 1
    if reported:
        _fill_buy(pilot, reported)
    _reconnect(pilot, reported, "Cancelled")
    ib = pilot.ib
    ib.fills = ib.wrapper.ib.fills
    complete = ib.reqCompletedOrders
    executions = ib.reqExecutions
    calls = []

    def during(apiOnly):
        result = complete(apiOnly)
        calls.append("completed")
        _fill_buy(pilot, 1)
        row = ib.executions[-1]
        row.execution.time = ib.now - timedelta(seconds=2)
        if delivery != "refresh":
            ib.wrapper.execDetails(-1, row.contract, Execution(**vars(row.execution)))
            assert len(ib.trades()[0].fills) == reported + 1
        if delivery == "session":
            ib.executions.pop()
        return result

    def read(request):
        calls.append("executions")
        return executions(request)

    ib.reqCompletedOrders, ib.reqExecutions = during, read
    item, = pilot.risk.read_state().pending
    assert pilot.run().status == "blocked"
    assert calls[-2:] == ["completed", "executions"]
    state = pilot.risk.read_state()
    assert state.pending == (item,) and not state.review_required
    assert pilot.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "KNOWN_PENDING"


@pytest.mark.parametrize("ack_execs", [False, True])
@pytest.mark.parametrize("quantity,average", [(3, 10), (0, 10), (1, 9)])
def test_early_partial_ack(monkeypatch, ack_execs, quantity, average):
    pilot = Harness(monkeypatch, paper=True, smoke_complete=True)
    _price(pilot, 10)
    _configure(pilot, {"QLD": 0.1})
    original = pilot.ib.placeOrder

    def place(contract, order):
        original(contract, order)
        assert order.totalQuantity == 10
        _fill_buy(pilot, 1)
        sdk = IB()
        sdk.wrapper.clientId = 1
        trade = Trade(contract, order, OrderStatus(orderId=order.orderId, status="PendingSubmit"))
        sdk.wrapper.trades[(1, order.orderId)] = trade
        sdk.wrapper.orderStatus(order.orderId, "Submitted", 1, 9, average, order.permId, 0, average, 1, "")
        if ack_execs:
            trade.fills = pilot.ib.executions.copy()
        return trade

    pilot.ib.placeOrder = place
    _call(pilot, 1)
    item, = pilot.risk.read_state().pending
    assert pilot.risk.session.read_state()["attempts"][item.attempt_id]["filled_quantity"] == 1
    if not quantity:
        pilot.ib.executions.clear()
        pilot.ib.positions.clear()
        pilot.ib.values["TotalCashValue"].value = "1000"
    else:
        _fill_buy(pilot, quantity - 1)
    _reconnect(pilot, quantity, "Cancelled")
    result = run_pilot_rehearsal(signal_date=DAY, runtime=pilot.runtime)
    state = pilot.risk.read_state()
    if quantity == 3:
        assert result.status == "completed" and not state.pending and state.filled_turnover_usd == 30
    else:
        assert result.status == "blocked" and state.review_required and state.pending == (item,)
