"""More than one attempt is an anomaly (review stop, nothing released), a second call and unknown proofs: one release choke point."""

from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest

from interactive_brokers_platform.application.v2_pilot_live_factory import build_pilot_cycle
from tests.pilot_outcome_support import _broker_book, _terminal_book
from tests.pilot_live_support import Harness
from tests.test_v2_pilot_live_working_settlement import _count_reserves, _submitted
from tests.test_v2_pre_submit_guard import PILOT_ACCOUNT


@pytest.fixture
def live(monkeypatch):
    fixture = Harness(monkeypatch, smoke_complete=True)
    fixture.initialize()
    return fixture


def _legacy_two_attempts(live):
    """A real QPK journal with a working order A and an UNKNOWN order B, which one-at-a-time never creates."""
    from quant_platform_kit.common.execution_state import AccountSubmissionSession
    from quant_platform_kit.common.models import ExecutionReport
    from quant_platform_kit.common.pilot_reservations import PilotOrderEvidence, PilotReservationGuard
    from tests.test_v2_pilot_config import CAP, BINDING

    cycle = build_pilot_cycle(live.runtime)
    facts = cycle.snapshot().risk
    one = live.order
    two = replace(live.order, quantity=1)
    item_a = live.risk.reserve_order(one, facts=facts)
    grant_a = live.risk.session.reserve(one, new_risk=True)
    live.risk.bind_submission(reservation_id=item_a.reservation_id, grant=grant_a)
    live.risk.session.dispatch(grant_a, one, lambda: ExecutionReport("QLD", "buy", 2, "Submitted", 0, None, "1:7"))
    bound_a = next(p for p in live.risk.read_state().pending if p.attempt_id == grant_a.attempt_id)
    working = replace(facts.exposure, working=(bound_a.order,))
    live.risk.reconcile_submission(
        reservation_id=bound_a.reservation_id, facts=replace(facts, exposure=working),
        outcome=PilotOrderEvidence(grant_a.attempt_id, "1:7", bound_a.order.order_key))
    session_b = AccountSubmissionSession(
        cycle.store, broker="ibkr", account_id=live.ns.account_id, owner_id=BINDING.strategy_id,
        profile=BINDING.strategy_id, intent_id="b" * 64, release_id=cycle.release_id,
        writer_identity=live.runtime.writer_identity)
    risk_b = PilotReservationGuard(
        session=session_b, limits=cycle.limits, load_record=lambda: CAP, state_store=cycle.cap,
        initialized_store=live.risk._initialized, max_observation_gap=live.runtime.max_observation_gap,
        now=live.runtime.now)
    item_b = risk_b.reserve_order(two, facts=replace(facts, exposure=working))
    grant_b = session_b.reserve(two, new_risk=True)
    risk_b.bind_submission(reservation_id=item_b.reservation_id, grant=grant_b)
    session_b.dispatch(grant_b, two, lambda: ExecutionReport("QLD", "buy", 1, "Unknown", 0, None, None))
    return bound_a, grant_b


def test_two_attempts_with_a_conflict_is_an_anomaly_review_stop(live, monkeypatch):
    bound_a, grant_b = _legacy_two_attempts(live)
    attempts = live.risk.session.read_state()["attempts"]
    assert {a["certainty"] for a in attempts.values()} == {"KNOWN_PENDING", "UNKNOWN"}
    before = live.risk.read_state().pending
    # A's native order id now maps to a different broker id: contradicting evidence. B has no proof at all.
    live.runtime = replace(live.runtime, read_order_keys=lambda: {(21, 1, 99): bound_a.order.order_key})
    reserves = _count_reserves(monkeypatch)
    live.plan = replace(live.plan, orders=())
    receipt = live.run()
    assert receipt.status == "blocked" and "PILOT_RECONCILIATION_REQUIRED" in receipt.reasons
    assert [p.attempt_id for p in live.risk.read_state().pending] == [p.attempt_id for p in before]
    assert {a["certainty"] for a in live.risk.session.read_state()["attempts"].values()} == {"KNOWN_PENDING", "UNKNOWN"}
    assert not reserves and not live.ib.writes and live.risk.read_state().review_required


def test_two_attempts_with_a_proven_first_order_is_an_anomaly_review_stop(live, monkeypatch):
    from ib_insync import LimitOrder, OrderStatus, Stock, Trade
    from quant_platform_kit.common.execution_state import AccountSubmissionSession
    from quant_platform_kit.common.models import ExecutionReport
    from quant_platform_kit.common.pilot_reservations import PilotReservationGuard
    from tests.test_v2_pilot_config import BINDING, CAP

    item = _submitted(live, earlier=True)
    _broker_book(live, 0)
    assert live.run().status == "completed"
    cycle = build_pilot_cycle(live.runtime)
    facts = cycle.snapshot().risk
    session_b = AccountSubmissionSession(
        cycle.store, broker="ibkr", account_id=live.ns.account_id, owner_id=BINDING.strategy_id,
        profile=BINDING.strategy_id, intent_id="b" * 64, release_id=cycle.release_id,
        writer_identity=live.runtime.writer_identity)
    risk_b = PilotReservationGuard(
        session=session_b, limits=cycle.limits, load_record=lambda: CAP, state_store=cycle.cap,
        initialized_store=live.risk._initialized, max_observation_gap=live.runtime.max_observation_gap,
        now=live.runtime.now)
    two = replace(live.order, quantity=1)
    item_b = risk_b.reserve_order(two, facts=facts)
    grant_b = session_b.reserve(two, new_risk=True)
    risk_b.bind_submission(reservation_id=item_b.reservation_id, grant=grant_b)
    session_b.dispatch(grant_b, two, lambda: ExecutionReport("QLD", "buy", 1, "Unknown", 0, None, None))
    # Order A is now provably cancelled with no fill; order B has no proof at all.
    live.ib.active = []
    cancelled = Trade(Stock("QLD", "SMART", "USD"), LimitOrder(
        "BUY", 2, 50, account=PILOT_ACCOUNT, permId=21, orderRef=item.attempt_id, filledQuantity=0, tif="DAY"),
        OrderStatus(status="Cancelled"))
    live.ib.reqCompletedOrders = lambda apiOnly: [cancelled]
    before = {p.attempt_id for p in live.risk.read_state().pending}
    reserves = _count_reserves(monkeypatch)
    live.plan = replace(live.plan, orders=())
    receipt = live.run()
    assert receipt.status == "blocked"
    assert {p.attempt_id for p in live.risk.read_state().pending} == before and len(before) == 2
    certainty = {k: a["certainty"] for k, a in live.risk.session.read_state()["attempts"].items()}
    assert certainty[item.attempt_id] == "KNOWN_PENDING" and "UNKNOWN" in certainty.values()
    assert not reserves and len(live.ib.writes) == 1 and live.risk.read_state().review_required


def test_next_call_only_settles_even_if_cancelled_before_first_return(live, monkeypatch):
    original = live.ib.placeOrder
    live.runtime = replace(live.runtime, read_order_keys=lambda: {
        (21, 1, 7): p.order.order_key for p in live.risk.read_state().pending} if live.ib.writes else {})

    def place_then_cancel(contract, order):
        trade = original(contract, order)
        # The cancellation is already visible before the first call returns.
        _terminal_book(live, SimpleNamespace(attempt_id=order.orderRef), 0)
        return trade

    live.ib.placeOrder = place_then_cancel
    live.plan = replace(live.plan, orders=(live.order, live.order))
    reserves = _count_reserves(monkeypatch)
    receipt = live.run()
    assert receipt.status == "completed", receipt.reasons
    assert len(live.risk.read_state().pending) == 1
    settled = live.run()
    assert settled.status == "completed" and settled.evidence.reconciliation.orders == "settled"
    assert len(live.ib.writes) == 1 and len(reserves) == 1
    assert not live.risk.read_state().pending
    [attempt] = live.risk.session.read_state()["attempts"].values()
    assert attempt["certainty"] == "TERMINAL"


@pytest.mark.parametrize("claimed,gross", [(1, Decimal(50)), (0, Decimal(1))])
def test_unknown_proof_that_the_account_fills_do_not_back_is_no_proof(monkeypatch, claimed, gross):
    from unittest.mock import Mock

    from quant_platform_kit.common.pilot_reservations import PilotUnknownResolution
    from interactive_brokers_platform.application import v2_pilot_live_outcomes as outcomes

    fills = (SimpleNamespace(order_key="k", quantity=Decimal(1), notional_usd=Decimal(49)),)
    facts, item = Mock(fills=fills), Mock(order=SimpleNamespace(order_key="k"))
    proof = PilotUnknownResolution("acct", "a", "1:7", "Cancelled", Decimal(claimed), gross, "a")
    monkeypatch.setattr(outcomes, "_verified_identity", lambda *a: ("expected",))
    monkeypatch.setattr(outcomes, "_completed_verdict", lambda *a: outcomes._Settlement(
        outcomes._Verdict.VERIFIED, proof))
    assert outcomes._unknown_resolution(Mock(), facts, "a", item, {}) is None
    good = replace(proof, filled_quantity=Decimal(1), filled_notional_usd=Decimal(49))
    monkeypatch.setattr(outcomes, "_completed_verdict", lambda *a: outcomes._Settlement(
        outcomes._Verdict.VERIFIED, good))
    assert outcomes._unknown_resolution(Mock(), facts, "a", item, {}) is good


def test_abandoned_reservation_is_released_on_trusted_facts_under_a_loss_lock(live, monkeypatch):
    from tests.test_v2_pilot_live_settlement import _abandon_a_reservation
    from tests.test_v2_pilot_live_working_settlement import _breach, _tick

    item = _abandon_a_reservation(live, monkeypatch, "none")
    plan, reserves = live.plan, _count_reserves(monkeypatch)
    _breach(live)
    for nav, pnl in (("940", "-60"), ("1000", "0")):
        _breach(live, nav, pnl)
        live.plan = plan
        _tick(live, 30)
        # While the loss is in the facts the reservation is kept. Once recovered, trusted facts release it
        # (a settle-only cycle, no new risk); the lock stays latched and nothing is ever submitted.
        recovered = nav == "1000"
        assert live.run().status == ("completed" if recovered else "blocked")
        state = live.risk.read_state()
        assert state.pending == (() if recovered else (item,))
        assert state.daily_latched_at and not reserves and not live.ib.writes


def test_a_review_that_appears_after_the_observation_still_blocks_the_release(live, monkeypatch):
    from quant_platform_kit.common.pilot_reservations import PilotReservationGuard

    item = _submitted(live)
    _terminal_book(live, item, 0)
    original = PilotReservationGuard.hold_pilot_observation

    def observe_then_gap(guard, *, facts):
        decision = original(guard, facts=facts)
        guard.record_observation_gap()
        return decision

    monkeypatch.setattr(PilotReservationGuard, "hold_pilot_observation", observe_then_gap)
    receipt = live.run()
    assert receipt.status == "blocked"
    state = live.risk.read_state()
    assert state.pending == (item,) and state.review_required and len(live.ib.writes) == 1
    assert live.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "KNOWN_PENDING"


def test_a_failed_partial_fill_journal_write_still_latches_the_breach(live, monkeypatch):
    from tests.test_v2_pilot_live_working_settlement import _attempt, _breach, _tick

    item = _submitted(live, earlier=True)
    plan, reserves = live.plan, _count_reserves(monkeypatch)
    _broker_book(live, 1)
    _breach(live)
    create = live.objects.create_text

    def fail_observed(key, value, content_type):
        if '"kind": "OBSERVED"' in value:
            raise OSError("unavailable")
        return create(key, value, content_type)

    monkeypatch.setattr(live.objects, "create_text", fail_observed)
    live.plan = plan
    _tick(live, 30)
    assert live.run().status == "blocked"
    state = live.risk.read_state()
    assert state.daily_latched_at and state.max_loss_latched_at and len(state.pending) == 1
    # The store recovers, NAV recovers and the order completes: the historic breach stays locked, nothing submits.
    monkeypatch.setattr(live.objects, "create_text", create)
    _terminal_book(live, item, 2)
    _breach(live, "1000", "0")
    for _ in range(2):
        live.plan = plan
        _tick(live, 30)
        live.run()
    state = live.risk.read_state()
    assert state.daily_latched_at and state.max_loss_latched_at and not state.pending
    assert _attempt(live, item)["certainty"] == "TERMINAL"
    assert not reserves and len(live.ib.writes) == 1
