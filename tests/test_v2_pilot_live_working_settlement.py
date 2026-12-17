"""Unified identity-checked settlement of working pilot orders, cancels and restarts."""

from dataclasses import replace
from decimal import Decimal
from datetime import timedelta

import pytest

from interactive_brokers_platform.application.v2_pilot_live_factory import PilotPlan, build_pilot_cycle
from interactive_brokers_platform.entrypoints.v2_pilot_live import run_pilot_live
from tests.pilot_live_support import Harness, TradingIB
from tests.pilot_outcome_support import _broker_book, _terminal_book
from tests.test_v2_pilot_facts import DAY
from tests.test_v2_pre_submit_guard import PILOT_ACCOUNT


@pytest.fixture
def live(monkeypatch):
    fixture = Harness(monkeypatch, smoke_complete=True)
    fixture.initialize()
    return fixture


def _submitted(live, *, earlier=False):
    day = DAY - timedelta(days=1) if earlier else DAY
    assert run_pilot_live(signal_date=day, runtime=live.runtime).status == "completed"
    [item] = live.risk.read_state().pending
    return item


def _attempt(live, item):
    return live.risk.session.read_state()["attempts"][item.attempt_id]


def _restart(live):
    writes = live.ib.writes
    live.ib = TradingIB(PILOT_ACCOUNT)
    live.ib.writes = writes
    live.runtime = replace(live.runtime, ib=live.ib, _working={})


def _assert_kept(live, receipt, item, certainty="KNOWN_PENDING"):
    assert receipt.status == "blocked" and "PILOT_RECONCILIATION_REQUIRED" in receipt.reasons
    state = live.risk.read_state()
    assert state.pending == (item,)
    assert _attempt(live, item)["certainty"] == certainty
    assert len(live.ib.writes) == 1


def test_submitted_then_conflicting_order_ref_is_rejected_and_kept(live):
    item = _submitted(live)
    _broker_book(live, 2)
    live.ib.executions[0].execution.orderRef = "other"
    _assert_kept(live, live.run(), item)
    assert _attempt(live, item)["filled_quantity"] == 0


@pytest.mark.parametrize("restart", [False, True])
def test_working_order_cancelled_with_no_fill_reaches_terminal_and_releases(live, restart):
    item = _submitted(live)
    if restart:
        _restart(live)
    _terminal_book(live, item, 0)
    receipt = live.run()
    assert receipt.status == "completed", receipt.reasons
    state = live.risk.read_state()
    assert not state.pending and not state.review_required and not state.fills
    attempt = _attempt(live, item)
    assert attempt["certainty"] == "TERMINAL" and attempt["filled_quantity"] == 0
    assert attempt["observation"]["status"] == "Cancelled" and len(live.ib.writes) == 1


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("completed_order", [True, False])
def test_submitted_then_complete_fill_settles_after_restart(live, restart, completed_order):
    item = _submitted(live)
    if restart:
        _restart(live)
    if completed_order:
        _terminal_book(live, item, 2)
    else:
        # Only the de-duplicated executions prove the order: no completed-order record exists.
        _broker_book(live, 2)
    receipt = live.run()
    assert receipt.status == "completed", receipt.reasons
    state = live.risk.read_state()
    assert not state.pending and not state.review_required and state.filled_turnover_usd == 100
    assert {f.execution_id for f in state.fills} == {"fill-0", "fill-1"}
    assert _attempt(live, item)["certainty"] == "TERMINAL" and len(live.ib.writes) == 1


@pytest.mark.parametrize("restart", [False, True])
def test_partial_fill_then_cancel_settles_fill_and_releases_remainder(live, restart):
    item = _submitted(live)
    _broker_book(live, 1)
    assert live.run().status == "completed"
    assert live.risk.read_state().pending[0].working.quantity == 1
    if restart:
        _restart(live)
    _terminal_book(live, item, 1)
    receipt = live.run()
    assert receipt.status == "completed", receipt.reasons
    assert receipt.evidence.reconciliation.orders == "settled"
    state = live.risk.read_state()
    assert not state.pending and not state.review_required and state.filled_turnover_usd == 50
    assert [f.execution_id for f in state.fills] == ["fill-0"]
    attempt = _attempt(live, item)
    assert attempt["certainty"] == "TERMINAL" and attempt["filled_quantity"] == 1
    assert len(live.ib.writes) == 1


def _other_account(live, item, completed, callback):
    completed.order.account = "other"


def _other_ref(live, item, completed, callback):
    completed.order.orderRef = "other"


def _replayed_id(live, item, completed, callback):
    live.ib.executions[0].execution.execId = "replayed"
    live.ib.executions[0].commissionReport.execId = "replayed"


def _unprovable_quantity(live, item, completed, callback):
    callback.remaining = 0


def _fill_regression(live, item, completed, callback):
    completed.order.filledQuantity = 0
    callback.filled = 0


@pytest.mark.parametrize("conflict", [_other_account, _other_ref, _replayed_id, _unprovable_quantity,
                                      _fill_regression])
def test_partial_then_cancel_conflict_keeps_reservation(live, conflict):
    item = _submitted(live)
    _broker_book(live, 1)
    assert live.run().status == "completed"
    [item] = live.risk.read_state().pending
    completed, callback = _terminal_book(live, item, 1)
    conflict(live, item, completed, callback)
    _assert_kept(live, live.run(), item)
    assert _attempt(live, item)["filled_quantity"] == 1
    assert live.risk.read_state().pending[0].working.quantity == 1


def test_cumulative_quantity_regression_is_not_settled(live):
    item = _submitted(live)
    _broker_book(live, 1)
    assert live.run().status == "completed"
    [item] = live.risk.read_state().pending
    _broker_book(live, 0)
    _assert_kept(live, live.run(), item)
    assert _attempt(live, item)["filled_quantity"] == 1


@pytest.mark.parametrize("fault", ["working", "read_error", "ambiguous_key"])
def test_restart_with_unprovable_outcome_keeps_full_reservation(live, fault):
    item = _submitted(live)
    _restart(live)
    quantity = 1 if fault == "working" else 2
    _terminal_book(live, item, quantity)
    if fault == "working":
        _broker_book(live, 1)
    elif fault == "read_error":
        def unavailable(apiOnly):
            raise TimeoutError()
        live.ib.reqCompletedOrders = unavailable
    else:
        live.runtime = replace(live.runtime, read_order_keys=lambda: {
            (21, 1, 7): item.order.order_key, (22, 1, 8): item.order.order_key})
    qualified = live.ib.qualified
    _assert_kept(live, live.run(), item)
    assert live.ib.qualified == qualified
    # Nothing is journaled while waiting; the full reservation still covers the order.
    assert fault == "ambiguous_key" or not live.risk.read_state().fills


def test_legacy_settle_route_rejects_pilot_scoped_attempts(live, monkeypatch):
    import threading
    from types import SimpleNamespace

    from flask import Flask

    from interactive_brokers_platform.application import settlement_route as route

    _submitted(live)
    store = build_pilot_cycle(live.runtime).settlement
    connects = []
    main = SimpleNamespace(STRATEGY_RUN_LOCK=threading.Lock(), connect_ib=lambda **kw: connects.append(kw))
    monkeypatch.setenv("IBKR_ORDER_SETTLEMENT_ENABLED", "true")
    monkeypatch.setattr(route, "authenticate_settlement", lambda: True)
    monkeypatch.setattr(route, "runtime_settlement_store", lambda main: store)
    with Flask(__name__).test_request_context("/settle", method="POST"):
        response, code = route.handle_settle(main)
    assert code == 409 and response == {"error": "settlement_pilot_scope"} and not connects
    assert not any("/observed/" in key for key in live.objects)
    assert main.STRATEGY_RUN_LOCK.acquire(blocking=False)


def _closed_account(live, item, completed, callback):
    completed.order.account = "other"


def _closed_ref(live, item, completed, callback):
    completed.order.orderRef = "other"


def _callback_remaining(live, item, completed, callback):
    callback.remaining = 1


def _callback_filled(live, item, completed, callback):
    callback.filled = 1


def _open_wrong_ref(live, item, completed, callback):
    _broker_book(live, 1)
    working = live.ib.active[0]
    working.order.permId, working.order.orderId, working.order.clientId = 21, 7, 1
    working.order.orderRef = "other"


@pytest.mark.parametrize("conflict", [_closed_account, _closed_ref, _callback_remaining, _callback_filled,
                                      _open_wrong_ref])
@pytest.mark.parametrize("restart", [False, True])
def test_conflicting_evidence_never_settles_through_a_weaker_proof(live, conflict, restart):
    item = _submitted(live)
    if restart:
        _restart(live)
    completed, callback = _terminal_book(live, item, 2)
    conflict(live, item, completed, callback)
    receipt = live.run()
    _assert_kept(live, receipt, item)
    assert live.risk.read_state().review_required
    assert _attempt(live, item)["filled_quantity"] == 0 and live.risk.read_state().pending == (item,)


@pytest.mark.parametrize("stage", ["open_partial", "closed_partial", "closed_lagging_fills"])
def test_waiting_for_evidence_is_not_a_review_stop_and_recovers_automatically(live, stage):
    item = _submitted(live)
    _restart(live)
    _broker_book(live, 1)
    if stage != "open_partial":
        live.ib.active = []
    receipt = live.run()
    assert receipt.status == "blocked" and "PILOT_RECONCILIATION_REQUIRED" in receipt.reasons
    state = live.risk.read_state()
    assert not state.review_required and [p.reservation_id for p in state.pending] == [item.reservation_id]
    assert _attempt(live, item)["certainty"] == "KNOWN_PENDING" and len(live.ib.writes) == 1
    if stage == "closed_lagging_fills":
        _broker_book(live, 2)
        live.ib.active = []
        expected = 100
    else:
        _terminal_book(live, item, 1)
        expected = 50
    receipt = live.run()
    assert receipt.status == "completed", receipt.reasons
    state = live.risk.read_state()
    assert not state.pending and not state.review_required and state.filled_turnover_usd == expected
    assert _attempt(live, item)["certainty"] == "TERMINAL" and len(live.ib.writes) == 1


def test_recovery_cycle_only_settles_and_never_submits_a_new_order(live):
    item = _submitted(live, earlier=True)
    plan = live.plan
    _restart(live)
    _terminal_book(live, item, 0)
    live.plan = plan
    receipt = live.run()
    assert receipt.status == "completed", receipt.reasons
    assert not live.risk.read_state().pending and len(live.ib.writes) == 1
    assert len(live.risk.session.read_state()["attempts"]) == 1
    # The next ordinary cycle goes through normal admission and may submit the new signal.
    live.ib.active, live.ib.executions, live.ib.positions = [], [], []
    live.ib.reqCompletedOrders = lambda apiOnly: []
    live.ib.trades = lambda: []
    live.ib.values["TotalCashValue"].value = "1000"
    live.runtime = replace(live.runtime, read_order_keys=dict)
    live.ib.now += timedelta(seconds=1)
    assert live.run().status == "completed" and len(live.ib.writes) == 2


def test_shared_settle_pending_refuses_pilot_records(live):
    from interactive_brokers_platform.application.order_settlement import PilotScopeError, settle_pending

    _submitted(live)
    store = build_pilot_cycle(live.runtime).settlement
    with pytest.raises(PilotScopeError, match="settlement_pilot_scope"):
        settle_pending(store, live.ib, resolver=lambda *a, **k: pytest.fail("pilot order observed"))
    assert not any("/observed/" in key for key in live.objects)


def _count_reserves(monkeypatch):
    from quant_platform_kit.common.execution_state import AccountSubmissionSession

    calls = []
    original = AccountSubmissionSession.reserve

    def counted(self, *args, **kwargs):
        calls.append(args)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(AccountSubmissionSession, "reserve", counted)
    return calls


def _clear_book(live):
    live.ib.active, live.ib.executions, live.ib.positions = [], [], []
    live.ib.reqCompletedOrders = lambda apiOnly: []
    live.ib.trades = lambda: []
    live.ib.values["TotalCashValue"].value = "1000"
    live.runtime = replace(live.runtime, read_order_keys=dict)
    live.ib.now += timedelta(seconds=1)


def test_second_order_waits_for_the_first_and_proceeds_after_settlement(live, monkeypatch):
    item = _submitted(live, earlier=True)
    base_plan = live.plan
    weights = {"QLD": Decimal("0.2")}
    plan = PilotPlan(weights, weights, True, (), (live.order,))
    _broker_book(live, 0)
    live.plan = plan
    reserves = _count_reserves(monkeypatch)
    receipt = live.run()
    assert receipt.status == "blocked" and receipt.reasons == ("PILOT_WORKING_ORDER_OPEN",)
    assert not reserves and len(live.ib.writes) == 1
    assert [p.attempt_id for p in live.risk.read_state().pending] == [item.attempt_id]
    _terminal_book(live, item, 0)
    live.plan = plan
    assert live.run().status == "completed" and not reserves and len(live.ib.writes) == 1
    _clear_book(live)
    live.plan = base_plan
    final = live.run()
    assert final.status == "completed", final.reasons
    assert len(reserves) == 1 and len(live.ib.writes) == 2


@pytest.mark.parametrize("first", ["Filled", "Cancelled"])
def test_recovery_cycle_after_a_terminal_first_receipt_never_requests_a_grant(live, monkeypatch, first):
    from types import SimpleNamespace

    from tests.test_v2_pilot_facts import fill

    original = live.ib.placeOrder

    def acknowledged(*args):
        placed = original(*args)
        placed.order.permId = 21
        if first == "Filled":
            placed.orderStatus = SimpleNamespace(status="Filled", filled=2, avgFillPrice=50)
            placed.fills = [fill(eid, fee=0) for eid in ("fill-0", "fill-1")]
            for row in placed.fills:
                row.execution.acctNumber = PILOT_ACCOUNT
                row.execution.permId, row.execution.orderRef = 21, placed.order.orderRef
        else:
            placed.orderStatus = SimpleNamespace(status="Cancelled", filled=0)
        return placed

    live.ib.placeOrder = acknowledged
    run_pilot_live(signal_date=DAY - timedelta(days=1), runtime=live.runtime)
    [item] = live.risk.read_state().pending
    assert _attempt(live, item)["certainty"] == "TERMINAL"
    plan = live.plan
    _restart(live)
    _broker_book(live, 2 if first == "Filled" else 0)
    live.ib.active = []
    live.plan = plan
    reserves = _count_reserves(monkeypatch)
    receipt = live.run()
    assert receipt.status == "completed", receipt.reasons
    assert not live.risk.read_state().pending and not reserves and len(live.ib.writes) == 1


def _callback_remaining_1(live, callback):
    callback.remaining = 1


def _callback_filled_1(live, callback):
    callback.filled = 1


def _callback_price(live, callback):
    callback.avgFillPrice = 49


def _callback_account(live, callback):
    live.ib.writes[0][1].account = "other"


@pytest.mark.parametrize("change", [_callback_remaining_1, _callback_filled_1, _callback_price,
                                    _callback_account])
def test_full_fill_without_completed_order_rejects_any_conflicting_callback(live, change):
    item = _submitted(live)
    _restart(live)
    _, callback = _terminal_book(live, item, 2)
    live.ib.reqCompletedOrders = lambda apiOnly: []
    change(live, callback)
    _assert_kept(live, live.run(), item)
    assert live.risk.read_state().review_required and _attempt(live, item)["filled_quantity"] == 0


def test_completed_order_with_amount_conflict_is_rejected_before_any_release(live):
    item = _submitted(live)
    _, callback = _terminal_book(live, item, 2)
    callback.avgFillPrice = 49
    _assert_kept(live, live.run(), item)
    assert _attempt(live, item)["filled_quantity"] == 0


def test_open_order_with_an_empty_reference_is_a_conflict(live):
    item = _submitted(live)
    _broker_book(live, 1)
    working = live.ib.active[0]
    working.order.permId, working.order.orderId, working.order.clientId = 21, 7, 1
    working.order.orderRef = ""
    _assert_kept(live, live.run(), item)
    assert _attempt(live, item)["filled_quantity"] == 0


def test_legacy_settle_scans_once_and_does_not_hide_storage_errors(live, monkeypatch):
    import threading
    from types import SimpleNamespace

    from flask import Flask

    from interactive_brokers_platform.application import settlement_route as route

    store = build_pilot_cycle(live.runtime).settlement
    monkeypatch.setenv("IBKR_ORDER_SETTLEMENT_ENABLED", "true")
    monkeypatch.setattr(route, "authenticate_settlement", lambda: True)
    monkeypatch.setattr(route, "runtime_settlement_store", lambda main: store)

    def broken():
        raise RuntimeError("storage unavailable")

    monkeypatch.setattr(store, "records", broken)
    main = SimpleNamespace(STRATEGY_RUN_LOCK=threading.Lock(), connect_ib=lambda **kw: None)
    with Flask(__name__).test_request_context("/settle", method="POST"):
        response, code = route.handle_settle(main)
    assert code == 503 and response["status"] == "UNKNOWN"


def _tick(live, seconds):
    """Advance the synthetic clock and refresh the control, FUSE, quote, halt and heartbeat evidence."""
    from tests.test_v2_pre_submit_guard import _clear_marker, _healthy_observations

    from datetime import datetime

    live.ib.now += timedelta(seconds=seconds)
    now = live.ib.now
    live.runtime = replace(live.runtime, now=lambda: datetime.fromisoformat(live.ib.now.isoformat()),
                           monotonic=lambda: live.ib.now.timestamp())
    live.control["updated_at"] = (now - timedelta(seconds=30)).isoformat()
    live.fuse["generated_at"] = (now - timedelta(seconds=5)).isoformat()
    live.fuse["valid_until"] = (now + timedelta(seconds=60)).isoformat()
    live.quote = replace(live.quote, event_time=now, trade_time=now)
    live.halt, live.heartbeats = _clear_marker(now), _healthy_observations(now)


def _breach(live, nav="940", pnl="-60"):
    live.ib.values["NetLiquidation"].value = nav
    live.ib.values["UnrealizedPnL"].value = pnl


def test_loss_observed_while_waiting_stays_latched_after_nav_recovers(live, monkeypatch):
    item = _submitted(live, earlier=True)
    plan = live.plan
    _restart(live)
    _terminal_book(live, item, 2)
    live.ib.reqCompletedOrders = lambda apiOnly: (_ for _ in ()).throw(TimeoutError())
    _breach(live)
    reserves = _count_reserves(monkeypatch)
    live.plan = plan
    _tick(live, 30)
    receipt = live.run()
    assert receipt.status == "blocked", receipt.reasons
    state = live.risk.read_state()
    assert state.daily_latched_at and state.max_loss_latched_at and len(state.pending) == 1
    assert _attempt(live, item)["certainty"] == "KNOWN_PENDING" and not reserves and len(live.ib.writes) == 1
    # NAV recovers and the terminal proof arrives: the historic breach stays locked, nothing is submitted.
    _terminal_book(live, item, 2)
    _breach(live, "1000", "0")
    live.plan = plan
    for _ in range(2):
        _tick(live, 30)
        live.run()
    state = live.risk.read_state()
    assert state.daily_latched_at and state.max_loss_latched_at
    # A loss lock does not stop the settlement of an order already submitted: it releases, the lock stays.
    assert not state.pending and _attempt(live, item)["certainty"] == "TERMINAL"
    assert not reserves and len(live.ib.writes) == 1


def test_long_wait_past_the_observation_gap_never_reviews_and_then_recovers(live):
    item = _submitted(live)
    _restart(live)
    _broker_book(live, 1)
    for _ in range(6):
        _tick(live, 45)
        receipt = live.run()
        assert receipt.status == "blocked" and "PILOT_RECONCILIATION_REQUIRED" in receipt.reasons
        state = live.risk.read_state()
        assert not state.review_required and len(state.pending) == 1 and len(live.ib.writes) == 1
    _terminal_book(live, item, 1)
    _tick(live, 45)
    receipt = live.run()
    assert receipt.status == "completed", receipt.reasons
    state = live.risk.read_state()
    assert not state.pending and not state.review_required
