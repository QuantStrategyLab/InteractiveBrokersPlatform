"""Strict pilot integration with synthetic protected documents, object stores and IB."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from quant_platform_kit.common import session_guarded_execution_port as sessions
from quant_platform_kit.common.execution_state import (
    AccountSubmissionSession,
)
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard
from quant_platform_kit.common.runtime_control_client import (
    PilotControlRejected,
)
from quant_platform_kit.common.session_guarded_execution_port import (
    SessionGuardRejected,
)
from quant_platform_kit.risk.fuse_readback_store import (
    PilotFuseRejected,
)

from interactive_brokers_platform.application.v2_pilot_live_factory import (
    PilotPlan,
    build_pilot_cycle,
)
from interactive_brokers_platform.entrypoints.v2_pilot_live import run_pilot_live
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import (
    run_pilot_rehearsal,
)
from tests.pilot_live_support import Harness, age_after_reservation, cached_session
from tests.test_v2_pilot_config import NOW
from tests.test_v2_pilot_facts import DAY
from tests.test_v2_pre_submit_guard import (
    PILOT_ACCOUNT,
    _clear_marker,
    _healthy_observations,
    _normal_decision,
)


@pytest.fixture
def live(monkeypatch):
    fixture = Harness(monkeypatch, smoke_complete=True)
    fixture.initialize()
    return fixture


def test_single_bound_submission(live):
    receipt = live.run()
    assert receipt.status == "completed", receipt.reasons
    assert receipt.evidence and receipt.evidence.submitted == 1
    assert live.ib.qualified == 1 and live.reads == 2
    [(contract, order)] = live.ib.writes
    assert contract is live.ib.confirmed_contract
    assert (contract.conId, contract.primaryExchange) == (123, "TEST")
    assert type(order.totalQuantity) is int and type(order.lmtPrice) is float
    assert (contract.symbol, contract.secType, contract.currency) == ("QLD", "STK", "USD")
    assert (order.action, order.account, order.orderType, order.tif, order.totalQuantity, order.lmtPrice,
            order.outsideRth) == ("BUY", PILOT_ACCOUNT, "LMT", "DAY", 2, 50, False)
    [pending] = live.risk.read_state().pending
    assert pending.attempt_id == receipt.evidence.orders[0].attempt_id
    assert live.risk.session.read_state()["attempts"][pending.attempt_id]["certainty"] == "KNOWN_PENDING"
    assert live.run().status == "blocked"
    assert len(live.ib.writes) == 1


def _apply_control_fault(live, fault):
    if fault == "paused":
        live.control.update(halted=True)
    elif fault == "unreachable":
        live.timeout = True
    elif fault == "revision":
        live.control.update(revision=2)
    elif fault == "pause_resume":
        live.control.update(stop_revision=3)
    elif fault == "central":
        live.halt = None
    elif fault == "heartbeats":
        live.heartbeats.clear()
    elif fault == "stale":
        live.quote = replace(live.quote, event_time=NOW - timedelta(seconds=11))
    elif fault == "fuse":
        live.fuse.update(loss_breakers_armed=False)
    elif fault == "expired_fuse":
        live.fuse.update(valid_until=NOW.isoformat())


def _apply_broker_fault(live, monkeypatch, fault):
    if fault == "skew":
        live.ib.skew = 3
    elif fault == "cash":
        live.ib.values["SettledCash"].value = "102"
    elif fault == "loss":
        live.ib.values["NetLiquidation"].value = "970"
        live.ib.values["RealizedPnL"].value = "-30"
    elif fault == "evidence":
        live.ib.values["TotalCashValue"].value = "990"
    elif fault == "binding":
        def refuse(*args, **kwargs):
            raise PilotCapRejected("PILOT_RECONCILIATION_REQUIRED")
        monkeypatch.setattr(PilotReservationGuard, "require_bound", refuse)
    elif fault == "identity":
        live.ib.accounts.clear()


@pytest.mark.parametrize("fault,reason", [
    ("paused", "PILOT_STOP_ACTIVE"), ("unreachable", "PILOT_CONTROL_UNAVAILABLE"),
    ("revision", "PILOT_CONTROL_UNAVAILABLE"), ("pause_resume", "PILOT_CONTROL_UNAVAILABLE"),
    ("central", "CENTRAL_HALT:"), ("heartbeats", "BROKER_HEARTBEAT:"),
    ("stale", "PILOT_QUOTE_TIME"), ("skew", "PILOT_CLOCK_SKEW"),
    ("closed", "FUSE_SESSION_BLOCKED"), ("fuse", "FUSE_STATE_PRODUCER_INVALID"),
    ("expired_fuse", "FUSE_READBACK_STALE_FAIL_CLOSED"), ("cash", "PILOT_SETTLED_CASH"),
    ("loss", "PILOT_DAILY_LOSS_LATCHED"), ("evidence", "PILOT_LOSS_EVIDENCE_STOP"),
    ("binding", "PILOT_RECONCILIATION_REQUIRED"), ("identity", "PILOT_IDENTITY_MISMATCH"),
])
def test_final_rejection_after_qualification(live, monkeypatch, fault, reason):
    def change():
        _apply_control_fault(live, fault)
        _apply_broker_fault(live, monkeypatch, fault)

    if fault == "closed":
        def identity():
            if live.ib.qualified:
                live.ib.now = NOW.replace(hour=21)
            return live.identity
        live.runtime = replace(live.runtime, read_identity=identity)
    live.ib.on_qualify = change
    receipt = live.run()
    assert live.ib.qualified == 1 and not live.ib.writes
    assert receipt.status == "blocked" and any(code.startswith(reason) for code in receipt.reasons), receipt.reasons
    state = live.risk.read_state()
    attempts = live.risk.session.read_state()["attempts"]
    if fault in ("central", "heartbeats"):
        assert not attempts and not state.pending
    else:
        [attempt] = attempts.values()
        assert attempt["certainty"] == "TERMINAL"
        assert attempt["observation"]["status"] == "Rejected"
        assert receipt.evidence and receipt.evidence.submitted == 0 and receipt.evidence.rejected == 1
        assert receipt.evidence.orders[0].outcome == "Rejected"
        # Stale or disputed facts cannot settle even a definitive refusal.
        # An evidence stop or a closed session keeps even a never-submitted reservation until a legal recovery.
        # A loss lock alone does not: releasing a reservation whose order was never placed adds no risk.
        assert len(state.pending) == (1 if fault in ("closed", "evidence") else 0)
    if fault == "loss":
        assert state.daily_latched_at
    if fault == "evidence":
        assert state.loss_evidence_stopped_at
        live.ib.values["TotalCashValue"].value = "1000"
        live.plan = replace(live.plan, orders=())
        assert live.run().status == "completed"
        assert not live.risk.read_state().pending


@pytest.mark.parametrize("changes,reason", [
    ({"quantity": 3}, "PILOT_ORDER_LIMIT"),
    ({"symbol": "SHY"}, "PILOT_SYMBOL_NOT_ALLOWED"),
    ({"order_type": "market"}, "ORDER_INVALID"),
    ({"limit_price": 45}, "PILOT_LIMIT_DEVIATION"),
])
def test_first_refusal_stops_remaining_orders(live, changes, reason):
    live.plan = replace(live.plan, orders=(replace(live.order, **changes), live.order))
    receipt = live.run()
    assert not live.ib.writes and not live.ib.qualified
    assert reason in receipt.reasons, receipt.reasons


def test_clock_moves_during_control_read(live, monkeypatch):
    def delay():
        if live.reads == 2:
            live.ib.now += timedelta(seconds=4)

    age_after_reservation(monkeypatch, live, 8)
    live.on_control = delay
    assert live.run().reasons == ("PILOT_QUOTE_TIME",)
    assert not live.ib.writes and live.ib.qualified == 1


@pytest.mark.parametrize("update,reason", [
    (dict(bid=49.80), "PILOT_QUOTE_SPREAD"),
    (dict(event_time=NOW + timedelta(seconds=1)), "PILOT_QUOTE_TIME"),
    (dict(bid=50, ask=50.01), "PILOT_TARGET_MISMATCH"),
])
def test_final_permit_read_can_invalidate_the_reserved_order(live, update, reason):
    def update_cache():
        if live.reads == 2:
            live.quote = replace(live.quote, **update)

    live.on_control = update_cache
    receipt = live.run()
    assert receipt.reasons == (reason,)
    assert not live.ib.writes and not live.risk.read_state().pending


def test_unchanged_quote_expires_locally_during_final_permit_read(live, monkeypatch):
    # The broker's latest possible time is still one second behind the local clock.
    live.ib.skew = -2
    age_after_reservation(monkeypatch, live, 9)

    def delay():
        if live.reads == 2:
            live.ib.now += timedelta(seconds=1.25)

    live.on_control = delay
    assert live.run().reasons == ("PILOT_QUOTE_INVALID",)
    assert not live.ib.writes and not live.risk.read_state().pending


@pytest.mark.parametrize("paper", [True, False], ids=["paper", "live"])
def test_final_ask_moves_full_delta_inside_no_trade_band(monkeypatch, paper):
    import json

    from tests.test_v2_pilot_per_call import _configure

    pilot = Harness(monkeypatch, paper=paper)
    name = "pilot-execution-limits.v1"
    pilot.docs[name] = json.dumps(json.loads(pilot.docs[name]) | {"no_trade_band_bps": 999})
    if approval := pilot.runtime.paper_approval:
        pilot.runtime = replace(pilot.runtime, paper_approval=replace(approval, limits=pilot.runtime.approved().limits))
    _configure(pilot, {"QLD": 0.1})
    reads = 0

    def positions():
        nonlocal reads
        reads += 1
        if reads == 3:
            # Two shares at the new ask equal the band, even though the smoke order is one share.
            pilot.quote = replace(pilot.quote, bid=49.94, ask=49.95)
        return pilot.ib.positions

    pilot.ib.reqPositions = positions
    receipt = run_pilot_rehearsal(runtime=pilot.runtime, signal_date=DAY) if paper else pilot.run()
    assert reads >= 4 and receipt.reasons == ("PILOT_QUOTE_CHANGED",)
    assert not pilot.ib.writes and not pilot.risk.read_state().pending


@pytest.mark.parametrize("field", [
    "quote_source", "read_heartbeats", "read_halt", "read_document", "read_flex", "plan", "build_scaling_reader",
    "read_order_keys", "read_identity", "control_env", "now", "ib", "fuse", "namespace", "release",
])
def test_missing_component_cannot_build(live, field):
    with pytest.raises((SessionGuardRejected, ValueError, RuntimeError, AttributeError)):
        build_pilot_cycle(replace(live.runtime, **{field: None}))
    assert not live.ib.writes


def test_no_permission_or_unarmed_fuse_at_batch_start(live):
    with pytest.raises(PilotControlRejected):
        build_pilot_cycle(replace(live.runtime, control_env={}))
    live.fuse.update(loss_breakers_armed=False)
    with pytest.raises(PilotFuseRejected):
        build_pilot_cycle(live.runtime)
    receipt = live.run()
    assert receipt.status == "blocked" and receipt.reasons == ("FUSE_STATE_PRODUCER_INVALID",)
    live.fuse.update(loss_breakers_armed=True)
    live.control.update(halted=True)
    with pytest.raises(PilotControlRejected):
        live.run()
    assert not live.ib.writes


def test_live_and_paper_cannot_switch_by_request(live):
    for entry in (run_pilot_live, run_pilot_rehearsal):
        with pytest.raises(TypeError):
            entry(signal_date=DAY, runtime=live.runtime, **{"mode": "pilot_live"})
    with pytest.raises(ValueError, match="PILOT_PAPER_REQUIRED"):
        run_pilot_rehearsal(signal_date=DAY, runtime=live.runtime)
    for flags in ({"pilot_live_enabled": False}, {"paper_enabled": True}, {"live_enabled": True}):
        with pytest.raises(SessionGuardRejected):
            build_pilot_cycle(replace(live.runtime, guard=replace(live.runtime.guard, **flags)))
    assert not live.ib.writes


def test_older_book_expires_at_latest_possible_broker_time(live, monkeypatch):
    def delay():
        if live.reads == 2:
            live.ib.now += timedelta(seconds=1.5)
    # Leave exactly one second at the pre-NAV check, then cross the broker bound only.
    age_after_reservation(monkeypatch, live, 8)
    live.on_control = delay
    assert live.run().reasons == ("PILOT_QUOTE_TIME",)
    assert live.reads == 2 and not live.ib.writes


def test_cumulative_loss_is_persisted_before_order_checks(live):
    live.ib.values["NetLiquidation"].value = "940"
    live.ib.values["RealizedPnL"].value = "-60"
    live.plan = replace(live.plan, orders=(replace(live.order, quantity=3),))
    assert live.run().status == "blocked"
    assert live.risk.read_state().max_loss_latched_at
    assert not live.ib.writes and not live.ib.qualified


def test_halt_before_reservation_does_not_claim_symbol(live):
    live.halt = None
    assert live.run().status == "blocked"
    assert not live.ib.writes and not live.risk.session.read_state()["attempts"]
    assert not any(key.endswith("/qld/1.json") for key in live.objects)
    live.halt = _clear_marker()
    receipt = live.run()
    assert receipt.status == "completed" and receipt.evidence and receipt.evidence.submitted == 1
    assert len(live.ib.writes) == 1 and any(key.endswith("/qld/1.json") for key in live.objects)


def test_pre_dispatch_binding_refusal_never_reaches_adapter(live, monkeypatch):
    def reject(*args, **kwargs):
        raise PilotCapRejected("PILOT_RECONCILIATION_REQUIRED")

    monkeypatch.setattr(PilotReservationGuard, "require_bound", reject)
    assert live.run().status == "blocked"
    assert live.ib.qualified == 1 and not live.ib.writes
    assert not live.risk.read_state().pending
    [attempt] = live.risk.session.read_state()["attempts"].values()
    assert attempt["certainty"] == "TERMINAL"


def test_uninitialized_state_is_never_created_by_a_cycle(monkeypatch):
    pilot = Harness(monkeypatch)
    assert pilot.run().status == "blocked"
    assert not pilot.ib.writes and not pilot.ib.qualified


def test_second_order_cannot_ignore_new_pause(live):
    live.plan = replace(live.plan, orders=(live.order, replace(live.order, quantity=1)))

    def pause():
        if live.reads == 3:
            live.control.update(halted=True)

    live.on_control = pause
    receipt = live.run()
    assert receipt.status == "completed" and live.reads == 2
    with pytest.raises(PilotControlRejected) as stopped:
        live.run()
    assert stopped.value.reason == "PILOT_STOP_ACTIVE"
    assert len(live.ib.writes) == 1


@pytest.mark.parametrize("move", [False, True])
def test_sell_rechecks_the_reserved_ask_bound(live, move):
    from ib_insync import Position, Stock

    live.ib.positions = [Position(PILOT_ACCOUNT, Stock("QLD", "SMART", "USD"), 4, 50)]
    live.seed_baseline(positions={"QLD": 4})
    live.plan = replace(live.plan, orders=(replace(live.order, side="sell", limit_price=49.99),))
    if move:
        live.ib.on_qualify = lambda: setattr(live, "quote", replace(live.quote, bid=50., ask=50.01))
    receipt = live.run()
    if move:
        # The bound reservation no longer covers two shares at the latest ask.
        assert receipt.status == "blocked" and receipt.reasons == ("PILOT_RESERVATION_EXCEEDED",)
        assert not live.risk.read_state().review_required and not live.risk.read_state().pending
        assert live.ib.qualified == 1 and not live.ib.writes
    else:
        assert receipt.status == "completed", receipt.reasons
        assert len(live.ib.writes) == 1 and live.ib.writes[0][1].action == "SELL"
        assert live.risk.read_state().pending[0].order.notional_bound == 100


def test_drawdown_stop_during_qualification(live):
    from tests.test_v2_pre_submit_guard import _no_new_risk_decision

    live.runtime = replace(live.runtime, build_scaling_reader=lambda: lambda: (
        _no_new_risk_decision() if live.ib.qualified else _normal_decision()
    ))
    assert live.run().reasons == ("OD12_NO_NEW_RISK",)
    assert live.ib.qualified == 1 and not live.ib.writes


def test_foreign_account_owner_blocks_before_reservation(live):
    from quant_platform_kit.common.execution_state import claim_account_owner

    store = build_pilot_cycle(live.runtime).store
    claim_account_owner(store, broker="ibkr", account_id=PILOT_ACCOUNT, owner_id="other-owner")
    assert live.run().reasons == ("PILOT_EXECUTION_CLAIM_DENIED",)
    assert not live.risk.read_state().pending and not live.ib.writes


@pytest.mark.parametrize("fault", ["scaling", "empty_plan"])
def test_loss_observed_before_planning_survives_rebound(live, fault):
    from tests.test_v2_pre_submit_guard import _no_new_risk_decision

    runtime, plan = live.runtime, live.plan
    if fault == "scaling":
        live.runtime = replace(runtime, build_scaling_reader=lambda: _no_new_risk_decision)
    else:
        live.plan = PilotPlan({}, {}, False, ("INVALID",), ())
    live.ib.values["NetLiquidation"].value = "940"
    live.ib.values["RealizedPnL"].value = "-60"
    assert live.run().status == "blocked"
    state = live.risk.read_state()
    assert state.daily_latched_at and state.max_loss_latched_at
    live.runtime, live.plan = runtime, plan
    live.ib.values["NetLiquidation"].value = "1000"
    live.ib.values["RealizedPnL"].value = "0"
    assert "MAX_LOSS_REACHED" in live.run().reasons
    assert live.risk.read_state().max_loss_latched_at == state.max_loss_latched_at
    assert not live.ib.writes and not live.risk.session.read_state()["attempts"]


def test_disputed_evidence_persists_before_scaling(live):
    from tests.test_v2_pre_submit_guard import _no_new_risk_decision

    live.runtime = replace(live.runtime, build_scaling_reader=lambda: _no_new_risk_decision)
    live.ib.values["TotalCashValue"].value = "990"
    assert "PILOT_LOSS_EVIDENCE_STOP" in live.run().reasons
    assert live.risk.read_state().loss_evidence_stopped_at and not live.ib.writes


@pytest.mark.parametrize("weight,held,side", [("0.01", 0, "buy"), ("0.05", 0, "buy"), ("0.15", 2, "sell")])
def test_order_must_match_whole_share_target(live, weight, held, side):
    from ib_insync import Position, Stock

    if held:
        live.ib.positions = [Position(PILOT_ACCOUNT, Stock("QLD", "SMART", "USD"), held, 50)]
        live.seed_baseline(positions={"QLD": held})
    live.plan = replace(live.plan, frozen_targets={"QLD": Decimal("0.15")}, targets={"QLD": Decimal(weight)},
                        orders=(replace(live.order, side=side),))
    assert live.run().reasons == ("PILOT_TARGET_MISMATCH",)
    assert not live.ib.writes and not live.risk.read_state().pending


@pytest.mark.parametrize("held,first_side,first_weight,next_side", [
    (3, "sell", "0.05", "buy"),
    (1, "buy", "0.15", "sell"),
])
def test_unbound_reservation_cannot_reverse_next_order(live, monkeypatch, held, first_side, first_weight, next_side):
    from unittest.mock import Mock

    from ib_insync import Position, Stock

    live.ib.positions = [Position(PILOT_ACCOUNT, Stock("QLD", "SMART", "USD"), held, 50)]
    live.seed_baseline(positions={"QLD": held})
    weights = {"QLD": Decimal(first_weight)}
    live.plan = PilotPlan(weights, weights, True, (), (replace(live.order, side=first_side),))
    with monkeypatch.context() as patch:
        patch.setattr(AccountSubmissionSession, "reserve", Mock(side_effect=OSError("before grant")))
        with pytest.raises(OSError, match="before grant"):
            run_pilot_live(signal_date=DAY - timedelta(days=1), runtime=live.runtime)

    [pending] = live.risk.read_state().pending
    assert (pending.order.side, pending.order.quantity) == (first_side, 2)
    assert pending.attempt_id is None and pending.working is None
    assert not live.ib.writes and not live.risk.session.read_state()["attempts"]

    weights = {"QLD": Decimal("0.1")}
    live.plan = PilotPlan(weights, weights, True, (), (replace(live.order, side=next_side, quantity=1),))
    receipt = live.run()
    assert receipt.status == "blocked" and receipt.reasons == ("PILOT_TARGET_MISMATCH",)
    assert not live.ib.writes and not live.risk.session.read_state()["attempts"]
    assert live.risk.read_state().pending == (pending,)


@pytest.mark.parametrize("reason", ["CENTRAL_HALT:EXPIRED_MARKER", "BROKER_HEARTBEAT:STALE_SOURCE:ibkr_gateway"])
def test_final_calendar_delay_expires_health_without_reread(live, monkeypatch, reason):
    from unittest.mock import Mock

    if reason.startswith("CENTRAL"):
        live.halt["expires_at"] = (NOW + timedelta(seconds=1)).isoformat()
    else:
        live.heartbeats = _healthy_observations(NOW - timedelta(seconds=109))
    halt, heartbeats = Mock(return_value=live.halt), Mock(return_value=live.heartbeats)
    live.runtime = replace(live.runtime, read_halt=halt, read_heartbeats=heartbeats)
    reads = []

    def slow_calendar(**kwargs):
        if heartbeats.call_count == 2:
            reads.append((halt.call_count, heartbeats.call_count))
            live.ib.now += timedelta(seconds=2)
        return cached_session(**kwargs)

    monkeypatch.setattr(sessions, "resolve_market_session", slow_calendar)
    assert live.run().reasons == (reason,)
    assert reads == [(halt.call_count, heartbeats.call_count)]
    assert not live.ib.writes


@pytest.mark.parametrize("fault", ["empty", "timeout", "wrong_symbol", "wrong_id", "exchange", "two", "currency", "type"])
def test_failed_qualification_takes_no_reservation_or_grant(live, fault):
    def fail(contract):
        if fault == "timeout":
            raise TimeoutError()
        if fault == "empty":
            return []
        if fault == "two":
            return [contract, contract]
        field, value = {
            "wrong_symbol": ("symbol", "SHY"), "wrong_id": ("conId", 124),
            "exchange": ("primaryExchange", "OTHER"), "currency": ("currency", "HKD"),
            "type": ("secType", "OPT"),
        }[fault]
        setattr(contract, field, value)
        return [contract]

    live.ib.qualifyContracts = fail
    assert live.run().reasons == ("PILOT_CONTRACT_INVALID",)
    assert not live.risk.read_state().pending and not live.risk.session.read_state()["attempts"]
    assert not live.ib.writes


def test_downshifted_whole_share_floor(live):
    live.plan = replace(live.plan, targets={"QLD": Decimal("0.075")}, orders=(replace(live.order, quantity=1),))
    assert live.run().status == "completed"
    assert len(live.ib.writes) == 1 and live.ib.writes[0][1].totalQuantity == 1


def test_target_delta_changes_before_placement(live):
    live.ib.on_qualify = lambda: setattr(live, "quote", replace(live.quote, ask=50.01))
    assert live.run().reasons == ("PILOT_TARGET_MISMATCH",)
    assert not live.ib.writes


def test_limit_not_representable_by_adapter_is_rejected_before_claim(live):
    order = replace(live.order, limit_price=Decimal("49.99999999999999999"))
    live.plan = replace(live.plan, orders=(order,))
    assert live.run().reasons == ("ORDER_INVALID",)
    assert not live.risk.read_state().pending and not live.risk.session.read_state()["attempts"]
    assert not live.ib.qualified and not live.ib.writes


def test_pin_mutated_after_qualification_refuses_before_place(live):
    def mutate():
        if live.reads == 2:
            live.ib.confirmed_contract.conId = 124

    live.on_control = mutate
    assert live.run().reasons == ("PILOT_CONTRACT_INVALID",)
    assert not live.ib.writes


def test_zero_reason_precedes_target_evaluation_and_claim(live, monkeypatch):
    from interactive_brokers_platform.application import v2_pilot_live_factory as factory

    reasons = ("OTHER", "PILOT_ALL_ZERO_TARGETS")
    live.plan = replace(live.plan, reason_codes=reasons)
    with monkeypatch.context() as patch:
        patch.setattr(factory, "evaluate_pilot_targets", lambda **kw: pytest.fail("evaluated zero targets"))
        receipt = live.run()
    assert receipt.reasons == reasons and receipt.evidence.alerts == reasons
    assert receipt.evidence.planned == receipt.evidence.reserved == receipt.evidence.submitted == 0
    assert not live.ib.qualified and not live.ib.writes and not live.risk.session.read_state()["attempts"]
    live.plan = replace(live.plan, reason_codes=())
    assert live.run().status == "completed" and len(live.ib.writes) == 1
