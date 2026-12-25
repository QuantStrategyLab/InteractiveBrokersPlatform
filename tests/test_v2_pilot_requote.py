"""Re-quote ordinary pilot children against synthetic broker sessions and the account journal."""

from copy import copy
from dataclasses import replace
from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import Mock

from ib_insync import IB, OrderState, OrderStatus, Trade
import pytest

from interactive_brokers_platform.application import v2_pilot_status
from interactive_brokers_platform.application.v2_pilot_live_factory import _PilotCycle, _PilotSettlementStore
from interactive_brokers_platform.application.v2_pilot_order_keys import order_key_reader
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests.pilot_live_support import Harness, TradingIB, sessions
from tests.test_v2_pilot_children import _marker, _pilot, _price
from tests.test_v2_pilot_facts import DAY
from tests.test_v2_pilot_live_working_settlement import _breach, _count_reserves, _tick as _refresh
from tests.test_v2_pilot_per_call import _call, _configure, _fill_buy
from tests.test_v2_pilot_status import _text, _wiring, _write


def _tick(pilot, seconds):
    _refresh(pilot, seconds)
    pilot.runtime = replace(pilot.runtime, now=lambda: sessions.datetime.fromisoformat(pilot.ib.now.isoformat()))


def _requests(pilot):
    return [key for key in pilot.objects if key.endswith("/pilot_cancel_requested.json")]


def _working(pilot, filled=0, status="Submitted"):
    contract, order = pilot.ib.writes[-1]
    callback = OrderStatus(orderId=order.orderId, clientId=order.clientId, permId=order.permId,
                           status=status, filled=filled, remaining=order.totalQuantity - filled,
                           avgFillPrice=order.lmtPrice if filled else 0)
    trade = Trade(contract, copy(order), callback)
    pilot.ib.active = [trade]
    return trade


def _start(monkeypatch, *, smoke=False, cap=100):
    pilot = _pilot(monkeypatch, smoke=smoke, cap=cap)
    pilot.runtime = replace(pilot.runtime, max_observation_gap=timedelta(seconds=420))
    pilot.seed_baseline()
    _call(pilot, 1, smoke=smoke)
    send = pilot.ib.cancelOrder

    def cancel(order):
        assert _requests(pilot)
        return send(order)

    pilot.ib.cancelOrder = cancel
    _working(pilot)
    return pilot


def _closed(pilot, filled=0, status="Cancelled", *, callback=False):
    trade = _working(pilot, filled, status)
    pilot.ib.active = []
    sdk = IB()
    order = trade.order
    if callback:
        sdk.wrapper.openOrder(order.orderId, trade.contract, order, OrderState(status="Submitted"))
        sdk.wrapper.orderStatus(order.orderId, status, filled, order.totalQuantity - filled,
                                order.lmtPrice, order.permId, 0, order.lmtPrice, order.clientId, "")

    def completed(apiOnly):
        # On reconnect the SDK creates its own Trade with a default OrderStatus for the completed order.
        terminal = copy(order)
        terminal.orderId, terminal.clientId, terminal.filledQuantity = 0, 0, filled
        sdk.wrapper._results["completedOrders"] = []
        sdk.wrapper.completedOrder(trade.contract, terminal, OrderState(status=status))
        return sdk.wrapper._results.pop("completedOrders")

    pilot.ib.reqCompletedOrders = completed
    pilot.ib.trades = sdk.trades
    pilot.ib.wrapper = sdk.wrapper


def _restart(pilot):
    old = pilot.ib
    ib = pilot.ib = TradingIB(pilot.ns.account_id)
    ib.now, ib.writes, ib.cancels = old.now, old.writes, old.cancels
    ib.positions, ib.executions, ib.values = old.positions, old.executions, old.values

    def place(contract, order):
        trade = TradingIB.placeOrder(ib, contract, order)
        order.orderId += len(ib.writes) - 1
        order.permId = 14 + order.orderId
        return trade

    ib.placeOrder = place
    pilot.runtime = replace(pilot.runtime, ib=ib, _working={}, read_trade_confirmations=ib.confirmations,
                            read_order_keys=order_key_reader(pilot.runtime, ib, lambda: ib.now))
    _tick(pilot, 1)


def test_older_than_300_seconds_cancels_once_and_pending_cancel_does_not_settle(monkeypatch):
    pilot = _start(monkeypatch)
    [item] = pilot.risk.read_state().pending
    _tick(pilot, 300)
    _call(pilot, 0)
    assert not pilot.ib.cancels and not _requests(pilot)
    _tick(pilot, 1)
    for status in ("Submitted", "Submitted", "PendingCancel"):
        _working(pilot, status=status)
        evidence = _call(pilot, 0)
        assert evidence.alerts == ("PILOT_REQUOTE_PENDING",) and evidence.unresolved == 1
        assert pilot.risk.read_state().pending[0].reservation_id == item.reservation_id
        assert pilot.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "KNOWN_PENDING"
    [key] = _requests(pilot)
    assert pilot.objects.versions[key] == 1 and item.attempt_id in key
    [order] = pilot.ib.cancels
    assert order.orderRef == item.attempt_id
    pilot.ib.active = []
    assert pilot.run().status == "blocked" and pilot.risk.read_state().pending


@pytest.mark.parametrize("fault", ["lost_create", "crash", "send", "missing_trade", "after_send"])
def test_cancel_boundary_never_replays(monkeypatch, fault):
    pilot = _start(monkeypatch)
    _tick(pilot, 301)
    create = _PilotSettlementStore._create
    cancel = pilot.ib.cancelOrder

    def write(store, aid, suffix, data):
        assert create(store, aid, suffix, data)
        if fault == "crash":
            raise RuntimeError("crash before send")
        return fault != "lost_create"

    def unavailable(*args):
        raise TimeoutError()

    def send(order):
        trade = cancel(order)
        if fault == "send":
            raise TimeoutError()
        if fault == "after_send":
            monkeypatch.setattr(_PilotCycle, "_evidence", unavailable)
        return None if fault == "missing_trade" else trade

    evidence = _PilotCycle._evidence
    monkeypatch.setattr(_PilotSettlementStore, "_create", write)
    monkeypatch.setattr(pilot.ib, "cancelOrder", send)
    if fault == "crash":
        with pytest.raises(RuntimeError, match="crash before send"):
            pilot.run()
    elif fault == "lost_create":
        assert _call(pilot, 0).cancel_calls == 0
    else:
        result = pilot.run()
        assert result.status == "unknown" and result.reasons == ("PILOT_RECONCILIATION_REQUIRED",)
        assert result.evidence is not None
        assert result.evidence.cancel_calls == 1 and result.evidence.place_calls == 0
        assert result.evidence.count_states["cancelled"] == "measured"
        assert not result.submitted and not result.broker_terminal and not result.reconciled
    monkeypatch.setattr(_PilotCycle, "_evidence", evidence)
    assert len(_requests(pilot)) == 1
    _restart(pilot)
    _working(pilot)
    assert pilot.run().status == "completed"
    assert len(pilot.ib.cancels) == (0 if fault in ("crash", "lost_create") else 1)
    assert len(pilot.ib.writes) == 1 and pilot.risk.read_state().pending


def test_reconnect_partial_cancel_requires_independent_proof_then_uses_remaining_total(monkeypatch):
    pilot = _start(monkeypatch, cap=300)
    [item] = pilot.risk.read_state().pending
    _tick(pilot, 300)
    _restart(pilot)
    _fill_buy(pilot, 3)
    _working(pilot, 3)
    assert _call(pilot, 0).alerts == ("PILOT_REQUOTE_PENDING",)
    assert len(pilot.ib.cancels) == 1 and pilot.risk.read_state().pending == (item,)
    assert not pilot.runtime._working
    _restart(pilot)
    _closed(pilot, 3, "ApiCancelled")
    assert pilot.run().status == "blocked" and pilot.risk.read_state().pending == (item,)
    _restart(pilot)
    _closed(pilot, 3, "ApiCancelled", callback=True)
    _call(pilot, 0, settled=True)
    assert pilot.risk.read_state().filled_turnover_usd == 30
    _restart(pilot)
    _price(pilot, 9)
    _call(pilot, 1)
    order = pilot.ib.writes[-1][1]
    assert (order.lmtPrice, order.totalQuantity) == (9, 27)


def _assert_cancel_blocked(pilot, result, reason, trade, item):
    assert result.status == "blocked" and result.reasons == (reason,)
    assert not _requests(pilot) and not pilot.ib.cancels
    assert pilot.ib.active == [trade] and len(pilot.ib.writes) == 1
    [retained] = pilot.risk.read_state().pending
    assert (retained.reservation_id, retained.attempt_id) == (item.reservation_id, item.attempt_id)


@pytest.mark.parametrize(("fault", "reason"), [
    ("paper", "PILOT_CONTROL_UNAVAILABLE"),
    ("live", "PILOT_STOP_ACTIVE"),
    ("timeout", "PILOT_CONTROL_UNAVAILABLE"),
])
def test_stop_during_observation_prevents_cancel(monkeypatch, fault, reason):
    paper = fault == "paper"
    pilot = Harness(monkeypatch, paper=paper, smoke_complete=True)
    pilot.runtime = replace(pilot.runtime, max_observation_gap=timedelta(seconds=420))
    _configure(pilot, {"QLD": 0.1})
    _call(pilot, 1)
    trade = _working(pilot)
    [item] = pilot.risk.read_state().pending
    _tick(pilot, 301)
    if paper:
        monkeypatch.setattr(v2_pilot_status, "_STOPS", {})
        _write(_text())
        permit = v2_pilot_status.paper_permit_reader(_wiring(pilot).deployment, pilot.runtime.now)
        pilot.runtime = replace(pilot.runtime, paper_permit=permit)
    positions = pilot.ib.reqPositions

    def stop():
        if paper:
            _write(_text(2, False))
        elif fault == "timeout":
            pilot.timeout = True
        else:
            pilot.control.update(halted=True, stop_revision=2)
        return positions()

    pilot.ib.reqPositions = stop
    result = run_pilot_rehearsal(signal_date=DAY, runtime=pilot.runtime) if paper else pilot.run()
    _assert_cancel_blocked(pilot, result, reason, trade, item)


@pytest.mark.parametrize(("fault", "reason"), [
    ("active", "CENTRAL_HALT:OWNER_HALT"),
    ("missing", "CENTRAL_HALT:MISSING_MARKER"),
    ("unreadable", "CENTRAL_HALT_LOAD_FAILED"),
])
def test_central_halt_prevents_cancel(monkeypatch, fault, reason):
    pilot = _start(monkeypatch)
    [item] = pilot.risk.read_state().pending
    [trade] = pilot.ib.active
    _tick(pilot, 301)
    if fault == "unreadable":
        pilot.runtime = replace(pilot.runtime, read_halt=Mock(side_effect=TimeoutError()))
    elif fault == "missing":
        pilot.runtime = replace(pilot.runtime, read_halt=lambda: None)
    else:
        pilot.halt.update(halted=True, reason="OWNER_HALT")
    _assert_cancel_blocked(pilot, pilot.run(), reason, trade, item)


def test_three_requests_then_owner_review_leaves_fourth_working(monkeypatch):
    pilot = _start(monkeypatch)
    for n in range(1, 4):
        _working(pilot)
        _tick(pilot, 301)
        assert _call(pilot, 0).alerts == ("PILOT_REQUOTE_PENDING",)
        assert len(pilot.ib.cancels) == len(_requests(pilot)) == n
        _closed(pilot)
        _call(pilot, 0, settled=True)
        _call(pilot, 1)
    _working(pilot)
    _tick(pilot, 301)
    result = pilot.run()
    assert result.status == "blocked" and result.reasons == ("PILOT_REQUOTE_LIMIT",)
    assert len(pilot.ib.cancels) == len(_requests(pilot)) == 3
    assert len(pilot.ib.writes) == 4 and pilot.risk.read_state().pending
    grants = _count_reserves(monkeypatch)
    _restart(pilot)
    _fill_buy(pilot)
    _call(pilot, 0)
    assert not pilot.risk.read_state().pending
    assert pilot.risk.read_state().filled_turnover_usd == 100
    _call(pilot, 0)
    assert not grants and len(pilot.ib.writes) == 4
    assert not any(key.endswith("/qld/5.json") for key in pilot.objects)
    assert pilot.objects.versions[_marker(pilot, "requote-limit")] == 1


@pytest.mark.parametrize("reason", ["legacy", "smoke", "client", "ref", "loss", "pending_cancel"])
def test_requote_eligibility(monkeypatch, reason):
    pilot = _start(monkeypatch, smoke=reason == "smoke")
    if reason == "legacy":
        key = next(k for k in pilot.objects if k.endswith("/pilot_ack.json"))
        marker = json.loads(pilot.objects[key])
        del marker["metadata"]["acknowledged_at"]
        pilot.objects[key] = json.dumps(marker)
    elif reason == "client":
        pilot.ib.client = SimpleNamespace(clientId=2)
    elif reason == "ref":
        pilot.ib.active[0].order.orderRef = "other"
    elif reason == "loss":
        _breach(pilot)
    elif reason == "pending_cancel":
        _working(pilot, status="PendingCancel")
    _tick(pilot, 301)
    pilot.run()
    expected = int(reason in ("smoke", "loss"))
    assert len(pilot.ib.cancels) == len(_requests(pilot)) == expected
    assert len(pilot.ib.writes) == 1 and pilot.risk.read_state().pending
    if reason == "loss":
        assert pilot.risk.read_state().daily_latched_at


def test_partial_fill_does_not_reset_ack_clock(monkeypatch):
    pilot = _start(monkeypatch)
    _tick(pilot, 250)
    _fill_buy(pilot, 2)
    _working(pilot, 2)
    _call(pilot, 0)
    assert not _requests(pilot)
    _tick(pilot, 51)
    assert _call(pilot, 0).alerts == ("PILOT_REQUOTE_PENDING",)
    assert len(pilot.ib.cancels) == 1


def test_external_cancellation_ends_symbol(monkeypatch):
    pilot = _start(monkeypatch)
    _tick(pilot, 301)
    _closed(pilot)
    _call(pilot, 0, settled=True)
    _price(pilot, 9)
    _call(pilot, 0)
    assert not _requests(pilot) and len(pilot.ib.writes) == 1


def test_reconnect_zero_fill_can_settle_from_completed_order_without_callback(monkeypatch):
    pilot = _start(monkeypatch)
    _tick(pilot, 300)
    _restart(pilot)
    _working(pilot)
    assert _call(pilot, 0).alerts == ("PILOT_REQUOTE_PENDING",)
    _restart(pilot)
    _closed(pilot)
    _call(pilot, 0, settled=True)
    assert len(pilot.ib.cancels) == 1 and not pilot.runtime._working


def _near_cutoff(monkeypatch, seconds_before, *, smoke=False):
    pilot = _pilot(monkeypatch, smoke=smoke)
    # Advance directly from the fixture's 10:00 ET baseline to the last half hour.
    pilot.runtime = replace(pilot.runtime, max_observation_gap=timedelta(hours=6))
    pilot.seed_baseline()
    _tick(pilot, 5 * 3600 + 30 * 60 - seconds_before)
    return pilot


@pytest.mark.parametrize("smoke", [False, True])
def test_cutoff_stops_selection_before_any_claim_or_grant(monkeypatch, smoke):
    pilot = _near_cutoff(monkeypatch, 0, smoke=smoke)
    grants = _count_reserves(monkeypatch)
    for seconds in (0, 25 * 60):
        _tick(pilot, seconds)
        evidence = _call(pilot, 0)
        assert evidence.alerts == ("PILOT_PLACEMENT_WINDOW_CLOSED",)
        assert evidence.planned == 1 and not evidence.unresolved
    assert not grants and not pilot.ib.cancels
    assert not any(key.endswith(("/qld/1.json", "/qld/smoke.json")) for key in pilot.objects)


def test_cutoff_crossed_during_final_checks_refuses_dispatch(monkeypatch):
    pilot = _near_cutoff(monkeypatch, 1)
    final = _PilotCycle._final

    def delayed(cycle, order):
        final(cycle, order)
        pilot.ib.now += timedelta(seconds=1)

    monkeypatch.setattr(_PilotCycle, "_final", delayed)
    result = pilot.run()
    assert result.status == "blocked" and result.reasons == ("PILOT_PLACEMENT_WINDOW_CLOSED",)
    assert result.evidence is not None and result.evidence.alerts == result.reasons
    assert not pilot.ib.writes and not pilot.risk.read_state().pending


def test_complete_fill_at_cutoff_settles_without_next_placement(monkeypatch):
    pilot = _near_cutoff(monkeypatch, 1)
    _call(pilot, 1)
    _fill_buy(pilot)
    _tick(pilot, 1)
    assert _call(pilot, 0).alerts == ("PILOT_PLACEMENT_WINDOW_CLOSED",)
    assert not pilot.risk.read_state().pending and not pilot.ib.cancels
    assert pilot.risk.read_state().filled_turnover_usd == 100


@pytest.mark.parametrize("age", [1, 301])
def test_cutoff_cancels_once_then_settles_on_reconnect_without_requote(monkeypatch, age):
    pilot = _near_cutoff(monkeypatch, age)
    _call(pilot, 1)
    [item] = pilot.risk.read_state().pending
    _tick(pilot, age - 1)
    _restart(pilot)
    send = pilot.ib.cancelOrder

    def cancel(order):
        [key] = _requests(pilot)
        assert json.loads(pilot.objects[key])["metadata"]["end_of_day"] is True
        return send(order)

    pilot.ib.cancelOrder = cancel
    for status in ("Submitted", "Submitted", "PendingCancel"):
        _working(pilot, status=status)
        evidence = _call(pilot, 0)
        assert not evidence.alerts and evidence.unresolved == 1
        assert pilot.risk.read_state().pending[0].reservation_id == item.reservation_id
        _tick(pilot, 300)
    [key] = _requests(pilot)
    assert pilot.objects.versions[key] == 1
    [order] = pilot.ib.cancels
    assert order.orderRef == item.attempt_id
    _restart(pilot)
    _closed(pilot)
    _call(pilot, 0, settled=True)
    _tick(pilot, 599)
    assert not _call(pilot, 0).alerts
    assert len(pilot.ib.writes) == len(pilot.ib.cancels) == 1
    assert not any(key.endswith("/qld/2.json") for key in pilot.objects)


def test_end_of_day_cancel_uncertainty_keeps_reservation_and_never_resends(monkeypatch):
    pilot = _near_cutoff(monkeypatch, 300)
    _call(pilot, 1)
    _working(pilot)
    _tick(pilot, 300)
    send = pilot.ib.cancelOrder

    def timeout(order):
        send(order)
        raise TimeoutError()

    pilot.ib.cancelOrder = timeout
    result = pilot.run()
    assert result.status == "unknown" and result.reasons == ("PILOT_RECONCILIATION_REQUIRED",)
    _restart(pilot)
    _working(pilot)
    assert _call(pilot, 0).unresolved == 1
    assert len(_requests(pilot)) == len(pilot.ib.cancels) == len(pilot.ib.writes) == 1


def test_request_write_crossing_close_does_not_send(monkeypatch):
    pilot = _near_cutoff(monkeypatch, 60)
    _call(pilot, 1)
    _working(pilot)
    _tick(pilot, 60 + 30 * 60 - 2)
    create = _PilotSettlementStore._create

    def delayed(store, aid, suffix, data):
        created = create(store, aid, suffix, data)
        pilot.ib.now += timedelta(seconds=2)
        return created

    monkeypatch.setattr(_PilotSettlementStore, "_create", delayed)
    assert pilot.run().reasons == ("FUSE_SESSION_BLOCKED",)
    assert len(_requests(pilot)) == 1 and not pilot.ib.cancels
    assert pilot.risk.read_state().pending


@pytest.mark.parametrize("fault", ["smoke", "stop", "client", "loss"])
def test_cutoff_cancel_eligibility(monkeypatch, fault):
    smoke = fault == "smoke"
    pilot = _near_cutoff(monkeypatch, 300, smoke=smoke)
    _call(pilot, 1, smoke=smoke)
    trade = _working(pilot)
    [item] = pilot.risk.read_state().pending
    _tick(pilot, 300)
    if fault == "stop":
        pilot.halt.update(halted=True, reason="OWNER_HALT")
    elif fault == "client":
        pilot.ib.client = SimpleNamespace(clientId=2)
    elif fault == "loss":
        _breach(pilot)
    result = pilot.run()
    if fault == "stop":
        _assert_cancel_blocked(pilot, result, "CENTRAL_HALT:OWNER_HALT", trade, item)
    expected = int(fault in ("smoke", "loss"))
    assert len(pilot.ib.cancels) == len(_requests(pilot)) == expected
    assert len(pilot.ib.writes) == 1 and pilot.ib.active == [trade]
    assert pilot.risk.read_state().pending[0].attempt_id == item.attempt_id


def test_end_of_day_cancel_is_separate_from_three_requote_requests(monkeypatch):
    pilot = _near_cutoff(monkeypatch, 4 * 301)
    for _ in range(3):
        _call(pilot, 1)
        _working(pilot)
        _tick(pilot, 301)
        assert _call(pilot, 0).alerts == ("PILOT_REQUOTE_PENDING",)
        _closed(pilot)
        _call(pilot, 0, settled=True)
    _call(pilot, 1)
    _working(pilot)
    _tick(pilot, 301)
    assert not _call(pilot, 0).alerts
    requests = [json.loads(pilot.objects[key])["metadata"] for key in _requests(pilot)]
    assert len(requests) == len(pilot.ib.cancels) == 4
    assert requests.count({"symbol": "QLD", "trade_date": DAY.isoformat()}) == 3
    assert sum(row.get("end_of_day", False) for row in requests) == 1
    assert not any(key.endswith("/requote-limit.json") for key in pilot.objects)
