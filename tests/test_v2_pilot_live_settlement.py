"""Terminal receipt, fill settlement and refusal tests for the strict pilot."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common.execution_state import AccountSubmissionSession
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard

from interactive_brokers_platform.entrypoints.v2_pilot_live import run_pilot_live
from tests.pilot_live_support import Harness, TradingIB
from tests.pilot_outcome_support import (
    _broker_book,
    _partial_ack,
)
from tests.test_v2_pilot_facts import DAY, fill
from tests.test_v2_pre_submit_guard import PILOT_ACCOUNT


@pytest.fixture
def live(monkeypatch):
    fixture = Harness(monkeypatch, smoke_complete=True)
    fixture.initialize()
    return fixture



@pytest.mark.parametrize("conflict,restart", [
    (None, False), (None, True), ("permanent", False), ("permanent", True),
    ("fill_ref", False), ("client", False), ("missing_ack", True), ("ack-different", True),
])
def test_terminal_receipt_requires_matching_execution_identity(live, conflict, restart):
    original = live.ib.placeOrder

    def filled(*args):
        placed = original(*args)
        placed.order.permId = 22 if conflict == "permanent" else 21
        placed.orderStatus = SimpleNamespace(status="Filled", filled=2, avgFillPrice=50)
        ids = ["ack-different"] if conflict == "ack-different" else ["fill-0", "fill-1"]
        placed.fills = [fill(eid, fee=0) for eid in ids]
        for row in placed.fills:
            row.execution.acctNumber = PILOT_ACCOUNT
            row.execution.permId = placed.order.permId
            row.execution.orderRef = placed.order.orderRef
        if conflict == "client":
            placed.fills[0].execution.clientId = 2
        return placed

    live.ib.placeOrder = filled
    assert live.run().status == "completed"
    [item] = live.risk.read_state().pending
    assert live.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "TERMINAL"
    if restart:
        live.ib = TradingIB(PILOT_ACCOUNT)
        live.runtime = replace(live.runtime, ib=live.ib, _working={})
    _broker_book(live, 2)
    if conflict == "fill_ref":
        live.ib.executions[0].execution.orderRef = "other"
    if conflict == "missing_ack":
        del live.objects[next(key for key in live.objects if key.endswith("/pilot_ack.json"))]
    receipt = live.run()
    state = live.risk.read_state()
    _assert_terminal_settlement(receipt, state, conflict, item)


def _assert_terminal_settlement(receipt, state, conflict, item):
    assert receipt.evidence
    assert receipt.reconciled == (conflict is None)
    if conflict:
        assert receipt.status == "blocked" and "PILOT_RECONCILIATION_REQUIRED" in receipt.reasons
        assert state.review_required and state.pending == (item,)
    else:
        assert receipt.status == "completed" and not state.review_required and not state.pending
        assert {f.execution_id for f in state.fills} == {"fill-0", "fill-1"}

        [settled] = receipt.evidence.settlements
        assert settled.attempt_id == item.attempt_id and settled.status == "Filled"
        assert float(settled.filled_quantity) == 2


def test_ack_working_partial_then_filled(live):
    assert live.run().status == "completed"
    for count in (0, 1, 1, 2):
        _broker_book(live, count)
        receipt = live.run()
        assert receipt.status == "completed", receipt.reasons
        assert receipt.evidence and receipt.evidence.reconciliation.fills == "matched"
        state = live.risk.read_state()
        assert not state.review_required and state.filled_turnover_usd == 50 * count
        if count < 2:
            [item] = state.pending
            assert item.working and item.working.quantity == 2 - count
        else:
            assert not state.pending
    [attempt] = live.risk.session.read_state()["attempts"].values()
    assert attempt["certainty"] == "TERMINAL" and attempt["filled_quantity"] == 2
    assert len(live.ib.writes) == 1

@pytest.mark.parametrize("initial_ack", [None, "missing", "fill-0"])
def test_first_snapshot_matches_partial_ack_before_settlement(live, initial_ack):
    _partial_ack(live, initial_ack)
    assert live.run().status == "completed"
    [item] = live.risk.read_state().pending
    for prices in ([49.9], [49.9, 50]):
        _broker_book(live, len(prices), prices=prices)
        receipt = live.run()
        state = live.risk.read_state()
        attempt = live.risk.session.read_state()["attempts"][item.attempt_id]
        if initial_ack == "missing":
            assert receipt.status == "blocked" and "PILOT_RECONCILIATION_REQUIRED" in receipt.reasons
            assert (state.review_required, state.pending) == (True, (item,))
            assert (attempt["certainty"], attempt["filled_quantity"]) == ("KNOWN_PENDING", 1)
        else:
            assert receipt.status == "completed" and not state.review_required
            assert bool(state.pending) == (len(prices) == 1)
            assert attempt["certainty"] == ("KNOWN_PENDING" if state.pending else "TERMINAL")
            assert attempt["filled_quantity"] == len(prices)
    assert len(live.ib.writes) == 1


@pytest.mark.parametrize("initial_ack", [None, "fill-0", "missing"])
def test_reordered_duplicate_fills_match_prior_execution_ids(live, initial_ack):
    if initial_ack:
        _partial_ack(live, initial_ack)
    assert live.run().status == "completed"
    if not initial_ack:
        _broker_book(live, 1, 49.9)
        assert live.run().status == "completed"
        assert live.risk.read_state().filled_turnover_usd == Decimal("49.90")
    _broker_book(live, 2, prices=[49.9, 50])
    first, second = live.ib.executions
    for rows in ([second, first, second], [first, second, first]):
        live.ib.executions = rows
        receipt = live.run()
        state = live.risk.read_state()
        if initial_ack == "missing":
            assert receipt.status == "blocked" and state.review_required and state.pending
            [attempt] = live.risk.session.read_state()["attempts"].values()
            assert attempt["certainty"] == "KNOWN_PENDING" and attempt["filled_quantity"] == 1
            break
        assert receipt.status == "completed", receipt.reasons
        assert not state.review_required and not state.pending
        assert len(state.fills) == 2 and state.filled_turnover_usd == Decimal("99.90")
    assert len(live.ib.writes) == 1


def test_repriced_prior_execution_cannot_be_replaced_by_new_fill(live):
    assert live.run().status == "completed"
    _broker_book(live, 1, 49.9)
    assert live.run().status == "completed"
    _broker_book(live, 2, prices=[50, 49.9])
    live.ib.executions.reverse()
    assert live.run().status == "blocked"
    [attempt] = live.risk.session.read_state()["attempts"].values()
    assert attempt["certainty"] == "KNOWN_PENDING" and attempt["filled_quantity"] == 1
    assert live.risk.read_state().review_required


def test_repeating_average_keeps_exact_fill_total(live):
    live.quote = replace(live.quote, bid=29.99, ask=30., trade_price=30.)
    live.plan = replace(live.plan, orders=(replace(live.order, quantity=3, limit_price=30),))
    assert live.run().status == "completed"
    _broker_book(live, 3, 30, prices=[29.99, 30, 30])
    for _ in range(2):
        receipt = live.run()
        assert receipt.status == "completed", receipt.reasons
        state = live.risk.read_state()
        assert state.filled_turnover_usd == Decimal("89.99") and not state.review_required and not state.pending


@pytest.mark.parametrize("restart", [False, True])
def test_repeating_partial_average_survives_replay_then_new_fill(live, restart):
    live.quote = replace(live.quote, bid=24.99, ask=25., trade_price=25.)
    live.plan = replace(live.plan, orders=(replace(live.order, quantity=4, limit_price=25),))
    assert live.run().status == "completed"
    for index, count in enumerate((3, 3, 4)):
        if restart and index == 1:
            live.ib = TradingIB(PILOT_ACCOUNT)
            live.runtime = replace(live.runtime, ib=live.ib, _working={})
        _broker_book(live, count, 25, prices=[24.99] + [25] * (count - 1))
        live.ib.executions.reverse()
        receipt = live.run()
        assert receipt.status == "completed", receipt.reasons
        state = live.risk.read_state()
        assert state.filled_turnover_usd == 25 * count - Decimal("0.01")
        assert bool(state.pending) == (count < 4) and not state.review_required


@pytest.mark.parametrize("price", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("filled", [0, 2])
def test_nonfinite_average_is_missing(live, price, filled):
    original = live.ib.placeOrder

    def acknowledge(*args):
        placed = original(*args)
        placed.orderStatus = SimpleNamespace(status="Filled" if filled else "Submitted",
                                             filled=filled, avgFillPrice=price)
        return placed

    live.ib.placeOrder = acknowledge
    receipt = live.run()
    [attempt] = live.risk.session.read_state()["attempts"].values()
    assert attempt["observation"]["average_fill_price"] is None
    assert attempt["filled_quantity"] == filled
    assert receipt.status == ("unknown" if filled else "completed")
    assert attempt["certainty"] == ("UNKNOWN" if filled else "KNOWN_PENDING")
    assert len(live.ib.writes) == 1 and live.risk.read_state().pending


@pytest.mark.parametrize("reported,actual", [(50, 49), (49, 50), (50, 50)])
@pytest.mark.parametrize("complete_ack", [False, True])
def test_terminal_requires_matching_gross_fills(live, reported, actual, complete_ack):
    original = live.ib.placeOrder

    def filled(*args):
        placed = original(*args)
        placed.orderStatus = SimpleNamespace(status="Filled", filled=2, avgFillPrice=reported)
        if complete_ack:
            placed.fills = [fill(f"fill-{i}", price=reported, fee=0) for i in range(2)]
        return placed

    live.ib.placeOrder = filled
    assert live.run().status == "completed"
    _broker_book(live, 2, actual)
    receipt = live.run()
    state = live.risk.read_state()
    # A status average alone is not evidence of additional turnover.
    expected = max(reported, actual) if complete_ack else actual
    assert len(live.ib.writes) == 1 and state.filled_turnover_usd == 2 * expected
    if reported != actual:
        assert receipt.status == "blocked" and "PILOT_RECONCILIATION_REQUIRED" in receipt.reasons
        assert state.review_required and len(state.pending) == 1
    else:
        assert receipt.status == "completed" and not state.review_required and not state.pending


def _abandon_a_reservation(live, monkeypatch, fault):
    from unittest.mock import Mock

    with monkeypatch.context() as patch:
        if fault == "prepared":
            patch.setattr(PilotReservationGuard, "bind_submission", Mock(side_effect=OSError("after grant")))
        else:
            patch.setattr(AccountSubmissionSession, "reserve", Mock(side_effect=OSError("before grant")))
        with pytest.raises(OSError):
            run_pilot_live(signal_date=DAY - timedelta(days=1), runtime=live.runtime)
    [item] = live.risk.read_state().pending
    assert not item.attempt_id and not live.ib.writes
    return item


def _assert_bind_failure_closed_as_unsubmitted(live):
    # QPK closes a grant whose bind failed as a definite non-submission (terminal, unfilled, no broker
    # order). That journal proof lets the abandoned reservation be released. The broker saw one order only.
    old = live.risk.session.read_state()["attempts"]
    closed = [a for a in old.values() if a["certainty"] == "TERMINAL"]
    assert len(old) == 2 and len(closed) == 1 and not closed[0]["filled_quantity"]
    assert not closed[0]["observation"]["broker_order_id"] and closed[0]["observation"]["status"] == "Rejected"


@pytest.mark.parametrize("fault", ["none", "prepared", "working"])
def test_orphan_recovery_requires_no_grant_and_no_broker_order(live, monkeypatch, fault):
    item = _abandon_a_reservation(live, monkeypatch, fault)
    live.ib.now += timedelta(seconds=1)
    if fault == "working":
        _broker_book(live, 0)
    receipt = live.run()
    if fault == "working":
        assert receipt.status == "blocked" and not live.ib.writes
        assert live.risk.read_state().pending == (item,)
        return
    # Releasing the abandoned reservation is settle-only: no order and no grant in that cycle.
    assert receipt.status == "completed", receipt.reasons
    assert receipt.evidence.reconciliation.orders == "settled"
    assert not live.risk.read_state().pending and not live.ib.writes
    live.ib.now += timedelta(seconds=1)
    receipt = live.run()
    assert receipt.status == "completed", receipt.reasons
    [new] = live.risk.read_state().pending
    assert new.attempt_id and new.reservation_id != item.reservation_id and len(live.ib.writes) == 1
    if fault == "prepared":
        _assert_bind_failure_closed_as_unsubmitted(live)


@pytest.mark.parametrize("point", ["post_cap", "final_bound"])
def test_refusal_inside_dispatch_is_terminal(live, monkeypatch, point):
    original = PilotReservationGuard.require_bound
    calls = 0

    def require_bound(self, **kwargs):
        nonlocal calls
        calls += 1
        original(self, **kwargs)
        if point == "post_cap":
            live.halt = None
        elif calls == 2:
            raise PilotCapRejected("STATE_CONFLICT")

    monkeypatch.setattr(PilotReservationGuard, "require_bound", require_bound)
    receipt = live.run()
    assert receipt.status == "blocked" and not live.ib.writes
    assert receipt.evidence and receipt.evidence.rejected == 1 and receipt.evidence.unresolved == 0
    [attempt] = live.risk.session.read_state()["attempts"].values()
    assert attempt["certainty"] == "TERMINAL"
    assert attempt["observation"]["broker_order_id"] is None
    if point == "post_cap":
        assert calls == 1 and receipt.reasons[0].startswith("CENTRAL_HALT:")
    else:
        assert calls == 2 and receipt.reasons == ("STATE_CONFLICT",)
        assert any("not_submitted" in key and "STATE_CONFLICT" in value for key, value in live.objects.items())


@pytest.mark.parametrize("rejected", [True, False])
def test_unreadable_cap_preserves_failure_receipt(live, monkeypatch, rejected):
    original = PilotReservationGuard.require_bound
    place = live.ib.placeOrder
    calls = 0

    def unavailable(self):
        raise OSError("storage unavailable")

    def require_bound(self, **kwargs):
        nonlocal calls
        calls += 1
        original(self, **kwargs)
        if calls == 2 and rejected:
            monkeypatch.setattr(GcsPilotCapStateStore, "load", unavailable)
            raise PilotCapRejected("STATE_CONFLICT")

    def timeout(*args):
        place(*args)
        monkeypatch.setattr(GcsPilotCapStateStore, "load", unavailable)
        raise TimeoutError()

    monkeypatch.setattr(PilotReservationGuard, "require_bound", require_bound)
    live.ib.placeOrder = timeout
    receipt = live.run()
    assert receipt.status == ("blocked" if rejected else "unknown")
    assert receipt.reasons[0] == ("STATE_CONFLICT" if rejected else "PILOT_RECONCILIATION_REQUIRED")
    assert "STATE_UNAVAILABLE" in receipt.reasons and receipt.evidence is not None
    assert receipt.evidence.place_calls == receipt.evidence.submitted == int(not rejected)
    assert receipt.evidence.reserved == 1 and receipt.evidence.rejected == (1 if rejected else None)
    assert receipt.evidence.count_states["rejected"] == ("measured" if rejected else "unknown")
    assert receipt.evidence.count_states["unresolved"] == "unknown"
    assert receipt.evidence.decision.attempt_id in live.risk.session.read_state()["attempts"]
    assert len(live.ib.writes) == (0 if rejected else 1)
    [attempt] = live.risk.session.read_state()["attempts"].values()
    assert attempt["certainty"] == ("TERMINAL" if rejected else "UNKNOWN")
    if rejected:
        assert any("not_submitted" in key and "STATE_CONFLICT" in value for key, value in live.objects.items())


@pytest.mark.parametrize("fault", ["wrong_id", "missing_owner", "missing_remaining", "missing_snapshot"])
def test_incomplete_reconciliation_stops_and_retains(live, fault):
    assert live.run().status == "completed"
    [item] = live.risk.read_state().pending
    _broker_book(live, 1)
    if fault == "wrong_id":
        live.runtime = replace(live.runtime, read_order_keys=lambda: {(21, 1, 8): item.order.order_key})
        live.ib.active[0].order.orderId = live.ib.executions[0].execution.orderId = 8
    elif fault == "missing_owner":
        live.runtime = replace(live.runtime, _working={})
    elif fault == "missing_remaining":
        live.ib.active = []
    else:
        live.ib.reqAllOpenOrders = lambda: None
    receipt = live.run()
    assert receipt.status == "blocked" and "PILOT_RECONCILIATION_REQUIRED" in receipt.reasons
    assert live.risk.read_state().pending == (item,) and len(live.ib.writes) == 1
    assert live.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "KNOWN_PENDING"
