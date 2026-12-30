"""Unknown-outcome settlement tests for the strict pilot on the synthetic harness."""

from dataclasses import replace

import pytest
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard

from tests.pilot_live_support import Harness, TradingIB
from tests.pilot_outcome_support import (
    _assert_unknown_blocks_new_signal,
    _broker_book,
    _terminal_book,
    _unknown_submission,
)
from tests.test_v2_pilot_facts import fill, trade
from tests.test_v2_pre_submit_guard import PILOT_ACCOUNT


@pytest.fixture
def live(monkeypatch):
    fixture = Harness(monkeypatch, smoke_complete=True)
    fixture.initialize()
    return fixture



@pytest.mark.parametrize("fault", ["timeout", "disconnect", "incomplete", "guard_after_place"])
def test_unknown_never_replayed_or_released_even_with_fill(live, fault):
    item = _unknown_submission(live, fault)
    assert live.run().status == "blocked"
    plan = live.plan
    _broker_book(live, 2)
    live.plan = plan
    assert live.run().status == "blocked"
    state = live.risk.read_state()
    assert state.review_required and state.pending == (item,) and state.filled_turnover_usd == 100
    assert not state.fills
    assert {f.execution_id for f in state.provisional_fills} == {"fill-0", "fill-1"}
    assert all(f.order_key == item.order.order_key for f in state.provisional_fills)
    assert live.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "UNKNOWN"
    assert len(live.ib.writes) == live.ib.qualified == 1

@pytest.mark.parametrize("fault,quantity", [("timeout", 2), ("incomplete", 2), ("disconnect", 1), ("timeout", 0)])
def test_unknown_settles_only_against_independent_terminal(live, fault, quantity):
    item = _unknown_submission(live, fault)
    _broker_book(live, quantity)
    assert live.run().status == "blocked"
    provisional = live.risk.read_state().provisional_fills
    assert len(provisional) == quantity
    _terminal_book(live, item, quantity)
    for _ in range(2):
        receipt = live.run()
        assert receipt.status == "completed", receipt.reasons
        state = live.risk.read_state()
        assert not state.pending and not state.review_required and not state.provisional_fills
        assert state.fills == provisional and state.filled_turnover_usd == 50 * quantity
    [attempt] = live.risk.session.read_state()["attempts"].values()
    assert attempt["certainty"] == "TERMINAL" and attempt["filled_quantity"] == quantity
    assert attempt["pilot_resolution"]["broker_order_id"] == "1:7"
    assert len(live.ib.writes) == live.ib.qualified == 1

def _set_order_ref_empty(live, item, completed, callback):
    completed.order.orderRef = ""


def _set_other_account(live, item, completed, callback):
    completed.order.account = "other"


def _bump_permanent_id(live, item, completed, callback):
    completed.order.permId += 1


def _bump_client(live, item, completed, callback):
    callback.clientId += 1


def _two_keys_for_one_order(live, item, completed, callback):
    live.runtime = replace(live.runtime, read_order_keys=lambda: {
        (21, 1, 7): item.order.order_key, (22, 1, 8): item.order.order_key,
    })


def _leave_remaining(live, item, completed, callback):
    callback.remaining = 1


def _duplicate_completed(live, item, completed, callback):
    live.ib.reqCompletedOrders = lambda apiOnly: [completed, completed]


def _non_terminal_status(live, item, completed, callback):
    completed.orderStatus.status = "Submitted"


def _short_quantity(live, item, completed, callback):
    completed.order.filledQuantity = 1


def test_unknown_completed_order_with_exact_fills_needs_no_average_callback(live):
    item = _unknown_submission(live, "timeout")
    _broker_book(live, 2)
    assert live.run().status == "blocked"
    completed, _ = _terminal_book(live, item)
    live.ib.trades = lambda: [completed]
    assert live.run().status == "completed"
    state = live.risk.read_state()
    assert not state.pending and state.filled_turnover_usd == 100
    assert len(live.ib.writes) == 1


def _different_average(live, item, completed, callback):
    callback.avgFillPrice = 49


def _changed_execution_id(live, item, completed, callback):
    live.ib.executions[0].execution.execId = "changed"
    live.ib.executions[0].commissionReport.execId = "changed"


def _completed_read_error(live, item, completed, callback):
    def unavailable(apiOnly):
        raise TimeoutError()
    live.ib.reqCompletedOrders = unavailable


_TERMINAL_CONFLICTS = {
    "reference": _set_order_ref_empty,
    "account": _set_other_account,
    "permanent_id": _bump_permanent_id,
    "client": _bump_client,
    "duplicate": _duplicate_completed,
    "status": _non_terminal_status,
    "quantity": _short_quantity,
    "amount": _different_average,
    "execution_id": _changed_execution_id,
    "read_error": _completed_read_error,
    "ambiguous_key": _two_keys_for_one_order,
    "remaining": _leave_remaining,
}

@pytest.mark.parametrize("conflict", [
    "reference", "account", "permanent_id", "client", "duplicate", "status", "quantity",
    "amount", "execution_id", "read_error", "ambiguous_key", "remaining",
])
def test_unknown_terminal_conflict_retains_reservation(live, conflict):
    item = _unknown_submission(live, "timeout")
    _broker_book(live, 2)
    assert live.run().status == "blocked"
    completed, callback = _terminal_book(live, item)
    _TERMINAL_CONFLICTS[conflict](live, item, completed, callback)
    receipt = live.run()
    assert receipt.status == "blocked" and "PILOT_RECONCILIATION_REQUIRED" in receipt.reasons
    state = live.risk.read_state()
    assert state.review_required and state.pending == (item,) and not state.fills
    assert len(state.provisional_fills) == 2 and state.filled_turnover_usd == 100
    assert live.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "UNKNOWN"
    assert not live.ib.RaiseRequestErrors and len(live.ib.writes) == 1

@pytest.mark.parametrize("conflict", ["fill_ref", "permanent", "submitted", "extra_callback", "callback_ref"])
def test_unknown_conflicting_identity_blocks_new_signal(live, conflict):
    from ib_insync import Trade

    item = _unknown_submission(live, "permanent" if conflict == "permanent" else "timeout")
    quantity = 0 if conflict in ("submitted", "extra_callback") else 2
    _, callback = _terminal_book(live, item, quantity)
    if conflict == "fill_ref":
        live.ib.executions[0].execution.orderRef = "other"
    elif conflict == "permanent":
        # Only the persisted receipt retains the original permId after a restart.
        live.ib.writes[0][1].permId = 21
    elif conflict == "submitted":
        callback.permId, callback.status = 22, "Submitted"
    elif conflict == "extra_callback":
        contract, order = live.ib.writes[0]
        extra = replace(callback, permId=22, status="Submitted")
        live.ib.trades = lambda: [Trade(contract, order, callback), Trade(contract, order, extra)]
    elif conflict == "callback_ref":
        live.ib.writes[0][1].orderRef = "other"
    live.runtime = replace(live.runtime, _working={})
    _assert_unknown_blocks_new_signal(live, item, quantity)


def test_unknown_does_not_offer_resolution_with_conflicting_open_order(live, monkeypatch):
    item = _unknown_submission(live, "timeout")
    _terminal_book(live, item, 0)
    working = trade("BUY")
    working.order.account, working.order.orderRef = PILOT_ACCOUNT, item.attempt_id
    working.order.permId, working.order.orderId = 22, 8
    working.order.totalQuantity, working.orderStatus.filled = 2, 0
    live.ib.cached = [working]
    live.runtime = replace(live.runtime, read_order_keys=lambda: {
        (21, 1, 7): item.order.order_key, (22, 1, 8): "other",
    })
    resolutions = []
    observe = PilotReservationGuard.observe_pilot_risk

    def capture(guard, *, facts, resolution=None, **kwargs):
        resolutions.append(resolution)
        return observe(guard, facts=facts, resolution=resolution, **kwargs)

    monkeypatch.setattr(PilotReservationGuard, "observe_pilot_risk", capture)
    _assert_unknown_blocks_new_signal(live, item, 0)
    assert resolutions == []


def test_missing_first_receipt_cannot_be_treated_as_empty(live, monkeypatch):
    create = live.objects.create_text

    def fail_ack(key, value, content_type):
        if key.endswith("/pilot_ack.json"):
            raise OSError("unavailable")
        return create(key, value, content_type)

    monkeypatch.setattr(live.objects, "create_text", fail_ack)
    item = _unknown_submission(live, "ack-different")
    _terminal_book(live, item)
    _assert_unknown_blocks_new_signal(live, item, 2)


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("ack", ["ack-different", "fill-0"])
def test_unknown_first_receipt_execution_ids_survive_restart(live, restart, ack):
    item = _unknown_submission(live, ack)
    if restart:
        writes = live.ib.writes
        live.ib = TradingIB(PILOT_ACCOUNT)
        live.ib.writes = writes
        live.runtime = replace(live.runtime, ib=live.ib, _working={})
    _terminal_book(live, item)
    if ack == "fill-0":
        assert live.run().status == "completed"
        assert not live.risk.read_state().pending
    else:
        _assert_unknown_blocks_new_signal(live, item, 2)
        assert {f.execution_id for f in live.risk.read_state().provisional_fills} == {"fill-0", "fill-1"}


def test_unknown_acknowledged_execution_on_another_order_is_not_coverage(live):
    from ib_insync import Position, Stock

    item = _unknown_submission(live, "ack-different")
    _terminal_book(live, item)
    other = fill("ack-different", fee=0)
    other.execution.acctNumber = PILOT_ACCOUNT
    other.execution.orderRef = "other"
    other.execution.permId, other.execution.orderId = 22, 8
    live.ib.executions.append(other)
    live.ib.positions = [Position(PILOT_ACCOUNT, Stock("QLD", "SMART", "USD"), 3, 50)]
    live.ib.values["TotalCashValue"].value = "850"
    live.runtime = replace(live.runtime, read_order_keys=lambda: {
        (21, 1, 7): item.order.order_key, (22, 1, 8): "other",
    }, _working={})
    assert live.run().status == "blocked"
    assert live.risk.read_state().pending == (item,)
    assert live.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "UNKNOWN"
