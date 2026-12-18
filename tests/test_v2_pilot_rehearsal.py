"""Ten isolated PAPER drills. Count actual FakeIB.placeOrder calls in every case."""

from dataclasses import fields, replace
from datetime import datetime, timedelta
from decimal import Decimal as D
import shutil
from typing import Literal
from unittest.mock import Mock

import pytest

from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected, StrictPilotCapGuardedExecutionPort

from interactive_brokers_platform.application.v2_pilot_rehearsal import RehearsalWindow
from interactive_brokers_platform.application.v2_pre_submit_guard import validate_v2_pre_submit_guard_config
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests.pilot_rehearsal_support import (
    APPROVAL, CONFIG, LIVE, NOW, ORDER, PAPER, REVIEW, STOP, FakeCycle, FakeIB, snapshot,
)


@pytest.fixture
def cycle(tmp_path):
    return FakeCycle(tmp_path, FakeIB())


def drill(
    cycle: FakeCycle, scenario: str, *reasons: str, submissions=0,
    status: Literal["completed", "blocked", "unknown"] = "blocked",
):
    ib = cycle.ib
    before = len(ib.writes)
    window = RehearsalWindow(scenario, ib.now, ib.now + timedelta(minutes=1), status, reasons, submissions)
    receipt = run_pilot_rehearsal(
        signal_date=ib.now.date(), runtime=replace(cycle.runtime, rehearsal=window),
    )
    assert len(ib.writes) - before == window.expected_submissions
    assert receipt.rehearsal == window and receipt.signal_date == window.starts_at.date()
    assert receipt.status == window.expected_status and receipt.reasons == window.expected_reasons
    assert receipt.evidence is not None
    assert receipt.evidence.submitted == submissions
    assert receipt.evidence.rejected == int(status == "blocked")
    return receipt.evidence


@pytest.mark.parametrize("order,held,reason", [
    (replace(ORDER, quantity=3), 2, "PILOT_ORDER_LIMIT"),
    (ORDER, 5, "PILOT_POSITION_LIMIT"),
    (replace(ORDER, symbol="SHY"), 2, "PILOT_SYMBOL_NOT_ALLOWED"),
])
def test_01_approved_plan_still_subject_to_limits(cycle, order, held, reason):
    cycle.ib.facts = snapshot(NOW, held=held)
    cycle.plan = (order, ORDER)
    evidence = drill(cycle, "bad-target", reason)
    assert evidence.planned == 2 and evidence.reserved == 0


def test_02_partial_fill_and_working_remainder_survive_restart(cycle, tmp_path):
    cycle.ib.partial = True
    first = drill(cycle, "partial", status="completed", submissions=1)
    assert first.orders[0].outcome == "PartiallyFilled"
    restarted = FakeCycle(tmp_path, cycle.ib, initialize=False, intent="c")
    state = restarted.risk.read_state()
    assert state.filled_turnover_usd == 49
    assert state.pending[0].working and state.pending[0].working.notional_bound == 50
    # 49 filled + 50 still working + 100 would exceed the approved 150.
    drill(restarted, "turnover", "PILOT_DAILY_TURNOVER_LIMIT")
    assert cycle.ib.writes == [ORDER]


def test_02_concurrent_cycle_cannot_spend_an_existing_reservation(cycle, tmp_path):
    competing = FakeCycle(tmp_path, cycle.ib, initialize=False, intent="c")
    reservation = cycle.risk.reserve_order(ORDER, facts=cycle.ib.facts)
    drill(competing, "concurrent-turnover", "PILOT_DAILY_TURNOVER_LIMIT")
    assert competing.risk.read_state().pending == (reservation,)


def test_03_pause_between_orders(cycle):
    cycle.plan = (ORDER, replace(ORDER, quantity=1))
    cycle.ib.after_write = lambda: setattr(cycle.ib, "paused", True)
    evidence = drill(cycle, "between-orders", STOP, submissions=1)
    first, second = evidence.orders
    assert first.attempt_id and first.outcome == "Submitted" and first.reservation_id
    assert second.attempt_id is None and evidence.unresolved == 1
    assert evidence.reconciliation.orders == "pending"
    cycle.ib.cancel_all()
    assert not cycle.ib.working


def test_04_pause_during_qualification(cycle):
    cycle.ib.on_qualify = lambda: setattr(cycle.ib, "paused", True)
    evidence = drill(cycle, "during-qualification", STOP)
    assert evidence.reserved == 1 and evidence.orders[0].final_stop_check_at == NOW
    attempt = cycle.risk.session.read_state()["attempts"][evidence.orders[0].attempt_id]
    assert attempt["certainty"] == "TERMINAL" and attempt["observation"]["status"] == "Rejected"


@pytest.mark.parametrize("fault,observed_version", [
    ({"configured": False}, "1"), ({"authenticated": False}, None), ({"role": None}, "1"),
    ({"version": 0}, "0"), ({"version": None}, None), ({"timeout": True}, None),
])
def test_05_control_unavailable(cycle, fault, observed_version):
    cycle.ib.control.update(fault)
    evidence = drill(cycle, "control-unavailable", "PILOT_CONTROL_UNAVAILABLE")
    assert evidence.orders[0].control_version == observed_version
    assert evidence.reconciliation.orders is None


def test_05_failed_read_does_not_reuse_previous_order_version(cycle):
    cycle.plan = (ORDER, replace(ORDER, quantity=1))
    cycle.ib.after_write = lambda: cycle.ib.control.update(timeout=True)
    evidence = drill(cycle, "control-timeout", "PILOT_CONTROL_UNAVAILABLE", submissions=1)
    first, second = evidence.orders
    assert first.control_version == "1" and second.control_version is None
    assert second.final_stop_check_at is None
    assert evidence.reconciliation.orders == "pending"


def test_05_final_control_read_times_out(cycle):
    cycle.ib.on_qualify = lambda: cycle.ib.control.update(timeout=True)
    evidence = drill(cycle, "final-control-timeout", "PILOT_CONTROL_UNAVAILABLE")
    assert evidence.orders[0].control_version is None
    assert evidence.orders[0].final_stop_check_at is None
    assert evidence.reconciliation.orders is None


@pytest.mark.parametrize("nav,reasons", [
    (980, ("PILOT_DAILY_LOSS_LATCHED",)),
    (950, ("MAX_LOSS_REACHED", "PILOT_DAILY_LOSS_LATCHED")),
])
def test_06_loss_latched_after_restart_and_rebound(tmp_path, cycle, nav, reasons):
    cycle.ib.facts = snapshot(NOW, nav=nav)
    drill(cycle, "loss", *reasons)
    cycle.ib.facts = snapshot(NOW)
    restarted = FakeCycle(tmp_path, cycle.ib, initialize=False, intent="c")
    drill(restarted, "loss-rebound", *reasons)
    state = restarted.risk.read_state()
    assert state.daily_latched_at == NOW
    assert (state.max_loss_latched_at == NOW) == (nav == 950)


@pytest.mark.parametrize("nav", [980, 950])
def test_06_reducing_sell_is_accepted_after_loss_lock_and_buy_is_not(cycle, nav):
    ib = cycle.ib
    ib.facts, ib.approval = snapshot(NOW, nav=nav), APPROVAL
    port = StrictPilotCapGuardedExecutionPort(
        ib, delegate_account_id=CONFIG.account_id, guard=cycle.risk, load_facts=lambda _: ib.facts,
    )
    assert port.submit_order(replace(ORDER, side="sell")).status == "Submitted"
    assert [order.side for order in ib.writes] == ["sell"]
    with pytest.raises(PilotCapRejected) as refused:
        port.submit_order(replace(ORDER, quantity=1))
    assert "PILOT_DAILY_LOSS_LATCHED" in refused.value.reasons


@pytest.mark.parametrize("changes", [
    None, {"source": "delayed"}, {"as_of": NOW - timedelta(seconds=11)},
    {"bid": D(51)}, {"bid": D(49)},
])
def test_07_market_data_failure_alerts(cycle, changes):
    facts = cycle.ib.facts
    quote = facts.exposure.quotes["QLD"]
    quotes = {} if changes is None else {"QLD": replace(quote, **changes)}
    cycle.ib.facts = replace(facts, exposure=replace(facts.exposure, quotes=quotes))
    evidence = drill(cycle, "bad-quote", "PILOT_QUOTE_INVALID")
    assert evidence.alerts == ("PILOT_QUOTE_INVALID",)


@pytest.mark.parametrize("delay", [0, 1])
def test_07_quote_age_at_place_order(cycle, delay):
    ib = cycle.ib
    limit = int(APPROVAL.limits.max_quote_age_seconds)
    exposure = ib.facts.exposure
    quote = replace(exposure.quotes["QLD"], as_of=NOW - timedelta(seconds=limit))
    ib.facts = replace(ib.facts, exposure=replace(exposure, quotes={"QLD": quote}))
    ib.on_qualify = lambda: setattr(ib, "now", NOW + timedelta(seconds=delay))
    if delay:
        evidence = drill(cycle, "quote-expired-during-qualification", "PILOT_QUOTE_INVALID")
        assert evidence.alerts == ("PILOT_QUOTE_INVALID",)
        assert evidence.orders[0].outcome == "Rejected"
    else:
        evidence = drill(cycle, "quote-at-limit", status="completed", submissions=1)
    assert evidence.quote_age_seconds == limit + delay


def test_08_disconnect_before_write(cycle):
    cycle.ib.connected = False
    evidence = drill(cycle, "disconnected", "PILOT_GATEWAY_UNAVAILABLE")
    assert evidence.orders[0].outcome == "Rejected"


def test_08_unknown_after_write_blocks_replay_and_restored_backup(cycle, tmp_path):
    ib = cycle.ib
    ib.timeout = True
    evidence = drill(cycle, "submit-timeout", REVIEW, status="unknown", submissions=1)
    assert evidence.decision and evidence.decision.pre_trade.facts_age_seconds.result == "unknown"
    attempt = evidence.orders[0]
    assert attempt.outcome == "UNKNOWN" and evidence.unresolved == 1
    assert evidence.reconciliation.orders is None
    assert cycle.risk.session.read_state()["attempts"][attempt.attempt_id]["certainty"] == "UNKNOWN"
    ib.timeout = False
    restored = tmp_path / "restored"
    shutil.copytree(tmp_path / PAPER.execution_marker, restored / PAPER.execution_marker)
    shutil.copyfile(tmp_path / PAPER.capital_state, restored / PAPER.capital_state)
    for root in (tmp_path, restored):
        restarted = FakeCycle(root, ib, initialize=False, intent="c")
        drill(restarted, "unknown-recovery", REVIEW)
        pending, = restarted.risk.read_state().pending
        assert pending.reservation_id == attempt.reservation_id and pending.attempt_id == attempt.attempt_id
    assert ib.writes == [ORDER]


@pytest.mark.parametrize("instant", [
    "2026-11-27T17:59:59+00:00",  # Early close
    "2026-07-07T19:59:59+00:00",  # Daylight time
    "2026-12-08T20:59:59+00:00",  # Standard time
])
def test_09_qualification_crosses_close(tmp_path, instant):
    ib = FakeIB(datetime.fromisoformat(instant))
    cycle = FakeCycle(tmp_path, ib)
    ib.on_qualify = lambda: setattr(ib, "now", ib.now + timedelta(seconds=1))
    drill(cycle, "close-boundary", "FUSE_SESSION_BLOCKED")


@pytest.mark.parametrize("field,value", [("clock_skew", 3), ("timezone", "UTC")])
def test_09_clock_invalid(cycle, field, value):
    setattr(cycle.ib, field, value)
    drill(cycle, "bad-clock", "PILOT_CLOCK_INVALID")


def test_10_full_emergency_stop(cycle, tmp_path):
    ib = cycle.ib

    def emergency_stop():
        assert ib.working
        ib.paused = True
        ib.scheduled = False
        ib.running = False
        ib.cancel_all()

    drill(cycle, "before-stop", status="completed", submissions=1)
    # The second cycle is already in flight when the operator stops the target.
    inflight = FakeCycle(tmp_path, ib, initialize=False, intent="c")
    inflight.plan = (replace(ORDER, quantity=1),)
    ib.on_qualify = emergency_stop
    drill(inflight, "emergency-stop", STOP)
    drill(inflight, "after-stop", STOP)
    assert ib.paused and not ib.scheduled and not ib.running
    assert ib.writes == [ORDER] and not ib.working


@pytest.mark.parametrize("name", [f.name for f in fields(PAPER)])
def test_no_live_resource_can_be_shared(cycle, name):
    shared = replace(LIVE, **{name: getattr(PAPER, name)})
    receipt = run_pilot_rehearsal(signal_date=NOW.date(), runtime=replace(cycle.runtime, live_namespace=shared))
    assert receipt.status == "blocked" and receipt.reasons == ("PILOT_APPROVAL_INVALID",)
    assert not cycle.calls and not cycle.ib.writes


PAPER_GUARD_MISMATCHES = [
    {"mode": "pilot_live", "paper_enabled": False, "pilot_live_enabled": True, "account_id": "synthetic"},
    {"paper_enabled": False}, {"live_enabled": True}, {"pilot_live_enabled": True},
    {"account_id": "synthetic"}, {"account_id": "DU0001"}, {"service_name": "other-paper"},
]


@pytest.mark.parametrize("changes", PAPER_GUARD_MISMATCHES)
def test_paper_guard_and_approval_binding(cycle, changes):
    runtime = replace(cycle.runtime, guard=replace(CONFIG, **changes))
    receipt = run_pilot_rehearsal(signal_date=NOW.date(), runtime=runtime)
    assert receipt.status == "blocked" and not cycle.calls and not cycle.ib.writes


def test_existing_live_guard_still_refuses_paper():
    guard = replace(CONFIG, mode="pilot_live", paper_enabled=False, pilot_live_enabled=True)
    assert "DU_ACCOUNT_NOT_ALLOWED_IN_PILOT_LIVE" in validate_v2_pre_submit_guard_config(guard)


PAPER_IDENTITY_MISMATCHES = [
    {"namespace": LIVE}, {"gateway_mode": "live"}, {"permission_source": "live"},
    {"live_credentials": True}, {"live_write_access": True},
    {"account_key": "other-key"}, {"target_id": "other-target"},
]


@pytest.mark.parametrize("changes", PAPER_IDENTITY_MISMATCHES)
def test_observed_adapter_must_match(cycle, changes):
    cycle.ib.identity = replace(cycle.ib.identity, **changes)
    receipt = run_pilot_rehearsal(signal_date=NOW.date(), runtime=cycle.runtime)
    assert receipt.status == "blocked" and not cycle.calls and not cycle.ib.writes


@pytest.mark.parametrize("overrides", [{"mode": "pilot_live"}, {"live_enabled": True}, {"account_id": "other"}])
def test_no_request_mode_switch(cycle, overrides):
    with pytest.raises(TypeError):
        run_pilot_rehearsal(signal_date=NOW.date(), runtime=cycle.runtime, **overrides)
    with pytest.raises(ValueError):
        run_pilot_rehearsal(signal_date=overrides, runtime=cycle.runtime)
    assert not cycle.calls and not cycle.ib.writes


def test_receipt_keeps_protected_evidence_out_of_diagnostics(cycle):
    receipt = run_pilot_rehearsal(signal_date=NOW.date(), runtime=cycle.runtime)
    assert receipt.status == "completed" and cycle.ib.writes == [ORDER]
    assert receipt.rehearsal is None
    limits = APPROVAL.limits
    assert receipt.approval_id == limits.approval_id and receipt.risk_tier == limits.risk_tier
    assert receipt.strategy_version == limits.strategy_version and receipt.calendar_version == limits.calendar_version
    assert receipt.evidence and receipt.evidence.orders[0].state_version
    assert receipt.evidence.facts_through == NOW and receipt.evidence.quote_age_seconds == 0
    assert receipt.evidence.cycle_id
    for value in (PAPER.account_id, limits.approval_id, receipt.evidence.cycle_id):
        assert value not in repr(receipt)


def test_failed_identity_read_and_uncertain_cycle_are_distinct(cycle):
    cycle.read_identity = Mock(side_effect=OSError(PAPER.account_id))
    receipt = run_pilot_rehearsal(signal_date=NOW.date(), runtime=cycle.runtime)
    assert receipt.status == "blocked" and not cycle.calls and not cycle.ib.writes
    assert PAPER.account_id not in repr(receipt)
    cycle.read_identity = Mock(return_value=cycle.ib.identity)
    cycle.run = Mock(side_effect=TimeoutError(PAPER.account_id))
    receipt = run_pilot_rehearsal(signal_date=NOW.date(), runtime=cycle.runtime)
    assert receipt.status == "unknown" and receipt.reasons == (REVIEW,)
    assert receipt.evidence is not None and receipt.submitted is None
    assert receipt.evidence.place_calls is receipt.evidence.cancel_calls is None
    assert set(receipt.evidence.count_states.values()) == {"unknown"}
    assert PAPER.account_id not in repr(receipt)
    cycle.run.assert_called_once()
