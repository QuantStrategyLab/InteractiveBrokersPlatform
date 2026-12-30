"""Pilot first-ack handling against the real SDK order: new orders start as PendingSubmit."""

from dataclasses import replace
import json
from types import SimpleNamespace
from typing import Any, cast

import pytest
from ib_insync import IB, OrderStatus, Trade

from interactive_brokers_platform.application.v2_pilot_live_factory import _PilotCycle
from tests.pilot_live_support import Harness, TradingIB
from tests.pilot_outcome_support import _broker_book


class AckIB(TradingIB):
    """Orders stay PendingSubmit until ``waitOnUpdate`` delivers the next scripted SDK event.

    Events go through the real ib_insync wrapper, so a refusal is the same
    ``error`` callback that turns the trade into Cancelled in production.
    """

    script: list
    sdk: Any = None
    trade: Any = None

    def placeOrder(self, contract, order):
        self.writes.append((contract, order))
        order.clientId, order.orderId = self.client.clientId, 7
        self.sdk = self.sdk or IB()
        self.sdk.wrapper.clientId = self.client.clientId
        self.trade = Trade(contract, order, OrderStatus(orderId=order.orderId, status="PendingSubmit"), [], [])
        self.sdk.wrapper.trades[(order.clientId, order.orderId)] = self.trade
        return self.trade

    def waitOnUpdate(self, timeout=0):
        if not self.script:
            return False  # deadline passed with no broker event
        event = self.script.pop(0)
        wrapper = self.sdk.wrapper
        if event == "error201":
            wrapper.error(7, 201, "Order rejected", "")
            return True
        filled, price = {"Filled": (2, 50), "Partial": (1, 50), "PartiallyFilled": (1, 50)}.get(event, (0, 0))
        wrapper.orderStatus(7, event, filled, 2 - filled, price, 21, 0, price, 1, "")
        return True


@pytest.fixture
def live_with(monkeypatch):
    def make(*script):
        live = Harness(monkeypatch, smoke_complete=True)
        ib: Any = live.ib
        ib.__class__ = AckIB  # same synthetic account state, SDK-ordered order events
        ib.script = list(script)
        live.initialize()
        return live
    return make


def _certainty(live):
    [attempt] = live.risk.session.read_state()["attempts"].values()
    return attempt["certainty"]


@pytest.mark.parametrize("script,status", [
    (["PreSubmitted"], "PreSubmitted"),
    (["ApiPending", "Submitted"], "Submitted"),
    (["Filled"], "Filled"),
])
def test_broker_confirmation_is_working_in_receipt_and_account_log(live_with, script, status):
    live = live_with(*script)
    receipt = live.run()
    assert receipt.status == "completed", receipt.reasons
    assert [o.outcome for o in receipt.evidence.orders] == [status]
    assert receipt.submitted and receipt.broker_terminal == (status == "Filled") and not receipt.reconciled
    assert _certainty(live) == ("TERMINAL" if status == "Filled" else "KNOWN_PENDING")
    assert len(live.ib.writes) == 1 and not live.ib.script


@pytest.mark.parametrize("script,status", [
    (["Partial"], "Partial"),
    (["PartiallyFilled"], "PartiallyFilled"),
])
def test_partial_is_working_in_receipt_and_account_log(live_with, script, status):
    live = live_with(*script)
    receipt = live.run()
    assert receipt.status == "completed", receipt.reasons
    assert [o.outcome for o in receipt.evidence.orders] == [status]
    assert receipt.submitted and not receipt.broker_terminal and not receipt.reconciled
    assert _certainty(live) == "KNOWN_PENDING"
    assert len(live.runtime._working) == 1 and len(live.ib.writes) == 1


@pytest.mark.parametrize("script,status", [
    (["error201"], "Cancelled"),  # the wrapper turns a broker order error into Cancelled
    (["Cancelled"], "Cancelled"),
    (["ApiCancelled"], "ApiCancelled"),
    (["Rejected"], "Rejected"),
])
def test_confirmed_cancel_or_reject_keeps_terminal_status_and_stops(live_with, script, status):
    live = live_with(*script)
    receipt = live.run()
    assert receipt.status == "unknown"
    assert receipt.reasons == ("PILOT_BROKER_ORDER_TERMINAL", "PILOT_RECONCILIATION_REQUIRED")
    assert [o.outcome for o in receipt.evidence.orders] == [status]
    assert receipt.submitted and receipt.broker_terminal and not receipt.reconciled
    assert _certainty(live) == "TERMINAL" and not live.runtime._working
    ack, = (json.loads(v)["metadata"] for k, v in live.objects.items() if k.endswith("/pilot_ack.json"))
    assert all(identity[1:3] == [1, 7] for identity in ack["identities"])
    assert len(live.ib.writes) == 1
    live.run()
    assert len(live.ib.writes) == 1  # never resent


def test_fill_after_confirmation_settles_on_the_next_cycle(live_with):
    live = live_with("Submitted")
    assert live.run().status == "completed" and _certainty(live) == "KNOWN_PENDING"
    live.ib.script.append("Filled")
    assert live.ib.waitOnUpdate()
    plan = live.plan
    _broker_book(live, 2)
    live.plan = replace(plan, orders=())
    receipt = live.run()
    assert receipt.status == "completed", receipt.reasons
    assert not live.risk.read_state().pending and _certainty(live) == "TERMINAL"
    assert len(live.ib.writes) == 1


@pytest.mark.parametrize("script", [[], ["PendingSubmit"], ["Inactive"]])
def test_unconfirmed_or_refused_is_unknown_everywhere_and_never_resent(live_with, script):
    live = live_with(*script)
    receipt = live.run()
    assert receipt.status == "unknown" and receipt.reasons == ("PILOT_RECONCILIATION_REQUIRED",)
    [item] = live.risk.read_state().pending
    assert _certainty(live) == "UNKNOWN"
    assert receipt.evidence.submitted == receipt.evidence.unresolved == 1
    assert live.run().status == "blocked"
    state = live.risk.read_state()
    assert state.review_required and state.pending == (item,)
    assert len(live.ib.writes) == 1


@pytest.mark.parametrize("configured,expected", [(7, 7), (500, 30), (-1, 0)])
def test_wait_is_bounded_by_configured_deadline_with_fixed_ceiling(configured, expected):
    clock, waited = [100.0], []

    def wait(timeout):
        waited.append(timeout)
        clock[0] += timeout / 2  # events keep arriving but the order never confirms
        return True

    runtime = SimpleNamespace(ack_timeout_seconds=configured, monotonic=lambda: clock[0],
                              ib=SimpleNamespace(waitOnUpdate=wait))
    trade = SimpleNamespace(orderStatus=SimpleNamespace(status="PendingSubmit"))
    with pytest.raises(TimeoutError):
        _PilotCycle._await_ack(cast(Any, SimpleNamespace(r=runtime)), trade)
    assert clock[0] - 100.0 <= expected and sum(waited) <= expected * 2


def test_confirmed_first_order_ends_the_call(live_with):
    live = live_with("PreSubmitted")
    live.plan = replace(live.plan, orders=(live.order, replace(live.order, quantity=1)))
    original = live.ib.waitOnUpdate
    live.runtime = replace(live.runtime, read_order_keys=lambda: {
        (21, 1, 7): item.order.order_key for item in live.risk.read_state().pending[:1]})

    def confirm_and_publish(timeout=0):
        ok = original(timeout)
        _broker_book(live, 0)  # the broker's open-order book now shows the working order
        return ok

    live.ib.waitOnUpdate = confirm_and_publish
    receipt = live.run()
    assert receipt.status == "completed" and not receipt.reasons
    assert receipt.evidence.submitted == 1
    assert len(live.ib.writes) == 1 and _certainty(live) == "KNOWN_PENDING"
