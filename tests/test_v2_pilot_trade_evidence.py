"""Protected facts from the existing pilot checks, calls and settlement decisions."""

from dataclasses import asdict, replace
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
import json
from unittest.mock import Mock

import pytest
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected

from interactive_brokers_platform.application import v2_pilot_live_orders as orders
from interactive_brokers_platform.application.v2_pilot_bound_guard import _BoundGuard
from interactive_brokers_platform.application.v2_pilot_rehearsal import PilotCheck
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests.pilot_live_support import Harness
from tests.test_v2_pilot_facts import DAY
from tests.test_v2_pilot_per_call import _configure, _fill_buy
from tests.test_v2_pilot_requote import _closed, _start, _tick


@pytest.fixture
def live(monkeypatch):
    pilot = Harness(monkeypatch, smoke_complete=True)
    pilot.initialize()
    return pilot


def _assert_check(item, value, limit, result="passed"):
    assert (Decimal(item.value), Decimal(item.limit), item.result) == (Decimal(value), Decimal(limit), result)


def test_guard_operands_and_two_distinct_fuse_reads(live, monkeypatch):
    payload = json.dumps(live.fuse).encode()
    reads = Mock(side_effect=[payload, payload + b" "])
    live.runtime.fuse.gcs_reader = reads
    live.control.update(revision=7, risk_revision=8, stop_revision=9)
    limit = live.runtime.approved().limits
    decisions = []
    evaluate = orders.evaluate_symbol_exposure

    def measure(**kwargs):
        result = evaluate(**kwargs)
        decisions.append(result)
        return result

    monkeypatch.setattr(orders, "evaluate_symbol_exposure", measure)
    receipt = live.run()
    e = receipt.evidence
    assert receipt.status == "completed" and receipt.submitted
    assert not receipt.broker_terminal and not receipt.reconciled
    assert "accepted" not in asdict(receipt)
    assert e and e.decision and e.decision.final
    assert e.decision.attempt_id == e.orders[0].attempt_id == live.ib.writes[0][1].orderRef
    assert e.decision.reservation_id == e.orders[0].reservation_id
    assert e.decision.approval_id == receipt.approval_id
    assert reads.call_count == live.reads == 2 and live.runtime.fuse.gcs_reader is reads
    assert e.decision.pre_trade.fuse_sha256 == sha256(payload).hexdigest()
    assert e.decision.final_check_completed and not e.decision.final_check_reasons
    final = e.decision.final
    assert final.fuse_sha256 == sha256(payload + b" ").hexdigest()
    assert (final.control_revision, final.risk_revision, final.stop_revision) == (7, 8, 9)
    pre_trade, bound, before_placement = decisions
    assert bound == before_placement
    for checks, decision in ((e.decision.pre_trade, pre_trade), (final, before_placement)):
        _assert_check(checks.order_notional_usd, decision.notional_bound, limit.max_order_notional_usd)
        _assert_check(checks.daily_turnover_usd, decision.projected_turnover_usd, limit.max_daily_turnover_usd)
        _assert_check(checks.capital_usd, 100, limit.cap_record.max_capital)
        _assert_check(checks.settled_cash_usd, 100, 987)
        _assert_check(checks.limit_deviation, 50, "2499.750")
    _assert_check(final.facts_age_seconds, 0, limit.max_facts_age_seconds)
    # The worst broker clock endpoint is one second beyond the diagnostic midpoint.
    _assert_check(final.clock_offset_seconds, 1, limit.max_clock_skew_seconds)
    _assert_check(final.quote_age_seconds["QLD.quote"], 1, limit.max_quote_age_seconds)
    _assert_check(final.quote_age_seconds["QLD.trade"], 1, limit.max_quote_age_seconds)


@pytest.mark.parametrize("fault", ["approval", "identity", "permit", "fuse"])
def test_paper_build_refusal_is_measured_before_any_attempt(monkeypatch, fault):
    p = Harness(monkeypatch, paper=True)
    if fault == "approval":
        p.runtime = replace(p.runtime, paper_approval=None)
    elif fault == "identity":
        p.runtime = replace(p.runtime, read_identity=Mock(side_effect=TimeoutError()))
    elif fault == "permit":
        p.runtime = replace(p.runtime, paper_permit=Mock(side_effect=TimeoutError()))
    else:
        p.initialize()
        p.fuse.update(loss_breakers_armed=False)
    receipt = run_pilot_rehearsal(runtime=p.runtime, signal_date=DAY, call_id="test-call")
    assert receipt.status == "blocked" and not p.ib.writes
    e = receipt.evidence
    assert e is not None and e.decision is not None
    assert e.decision.decision_id == receipt.call_id == "test-call"
    assert e.decision.attempt_id is e.decision.final is None
    missing = "not_checked" if fault == "approval" else "unknown"
    assert e.decision.pre_trade.facts_age_seconds.result == missing
    unresolved = "measured_zero" if fault == "fuse" else missing
    assert e.count_states == dict(planned=missing, unresolved=unresolved, reserved="measured_zero",
                                  cancelled="measured_zero", submitted="measured_zero", rejected="measured_zero")
    if fault == "fuse":
        assert e.decision.pre_trade.fuse_sha256 == sha256(json.dumps(p.fuse).encode()).hexdigest()


def test_changed_paper_stop_is_recorded_before_refusal(monkeypatch):
    p = Harness(monkeypatch, paper=True)
    p.initialize()
    p.ib.on_qualify = lambda: p.control.update(stop_revision=2)
    receipt = run_pilot_rehearsal(runtime=p.runtime, signal_date=DAY)
    assert receipt.status == "blocked" and receipt.reasons == ("PILOT_CONTROL_UNAVAILABLE",)
    e = receipt.evidence
    assert e and e.decision and e.decision.final and e.decision.attempt_id
    assert e.decision.pre_trade.stop_revision == 1 and e.decision.final.stop_revision == 2
    assert e.place_calls == 0 and not p.ib.writes


def test_pre_trade_refusal_has_no_grant_or_final_checks(live):
    live.plan = replace(live.plan, orders=(replace(live.order, quantity=3),))
    receipt = live.run()
    assert receipt.reasons == ("PILOT_ORDER_LIMIT",)
    e = receipt.evidence
    assert e and e.decision and e.planned == 1
    assert e.decision.attempt_id is e.decision.final is None
    _assert_check(e.decision.pre_trade.order_notional_usd, 150, 100, "failed")
    assert e.decision.pre_trade.daily_turnover_usd == PilotCheck("150.00", "300", "unknown")
    assert e.reserved == e.place_calls == e.cancel_calls == e.rejected == e.unresolved == 0
    assert not live.risk.session.read_state()["attempts"]


def test_cash_refusal_retains_the_failed_final_operand(live):
    live.ib.on_qualify = lambda: setattr(live.ib.values["SettledCash"], "value", "102")
    receipt = live.run()
    assert receipt.reasons == ("PILOT_SETTLED_CASH",)
    e = receipt.evidence
    assert e and e.decision and e.decision.final
    assert e.decision.attempt_id == e.orders[0].attempt_id
    assert e.rejected == e.reserved == 1 and e.place_calls == 0
    _assert_check(e.decision.final.settled_cash_usd, 100, 99, "failed")
    assert e.decision.final.capital_usd.result == "unknown"
    assert not e.decision.final_check_completed and e.decision.final_check_reasons == ("PILOT_SETTLED_CASH",)
    assert e.decision.final.fuse_sha256 is None and live.reads == 1


@pytest.mark.parametrize("seconds,reasons", [
    (11, ("PILOT_QUOTE_INVALID",)),
    (31, ("PILOT_RECONCILIATION_REQUIRED", "PILOT_FACTS_INCOMPLETE", "FACTS_STALE")),
])
def test_bound_refusal_distinguishes_the_earlier_quote_sample(live, monkeypatch, seconds, reasons):
    save = _BoundGuard._save

    def delay_write(guard, state, version, *, confirm=False):
        if guard.trade.decision.final is not None:
            monkeypatch.setattr(_BoundGuard, "_save", save)
            live.ib.now += timedelta(seconds=seconds)
        return save(guard, state, version, confirm=confirm)

    monkeypatch.setattr(_BoundGuard, "_save", delay_write)
    receipt = live.run()
    assert receipt.status == "blocked" and receipt.reasons == reasons
    assert receipt.evidence and receipt.evidence.decision
    decision = receipt.evidence.decision
    assert decision.attempt_id and decision.final
    assert not decision.final_check_completed and decision.final_check_reasons == reasons
    _assert_check(decision.final.quote_age_seconds["QLD.quote"], 1, 10)
    assert decision.final.facts_age_seconds.result == "unknown"
    assert receipt.evidence.rejected == 1 and not live.ib.writes


@pytest.mark.parametrize("timeout", [False, True])
def test_final_bound_error_exposes_only_public_codes(live, monkeypatch, timeout):
    bound = _BoundGuard.require_bound
    reason = "CENTRAL_HALT:review " + live.ns.account_id

    def refuse(guard, **kwargs):
        if guard.trade.decision.final is not None:
            if timeout:
                raise TimeoutError(reason)
            raise PilotCapRejected(reason)
        return bound(guard, **kwargs)

    monkeypatch.setattr(_BoundGuard, "require_bound", refuse)
    receipt = live.run()
    assert receipt.status == "blocked" and not live.ib.writes
    assert receipt.reasons == (("PILOT_FACTS_INCOMPLETE",) if timeout else (reason,))
    e = receipt.evidence
    assert e and e.decision and not e.decision.final_check_completed
    assert e.alerts == e.decision.final_check_reasons == ("PILOT_FACTS_INCOMPLETE" if timeout else "CENTRAL_HALT",)
    assert live.ns.account_id not in json.dumps(asdict(e), default=str)


def test_quote_age_uses_the_last_guard_clock(live):
    def delay():
        if live.reads == 2:
            live.ib.now += timedelta(seconds=4)

    live.quote = replace(live.quote, event_time=live.ib.now - timedelta(seconds=8))
    live.on_control = delay
    receipt = live.run()
    assert receipt.reasons == ("PILOT_QUOTE_TIME",)
    assert receipt.evidence and receipt.evidence.decision and receipt.evidence.decision.final
    checks = receipt.evidence.decision.final
    _assert_check(checks.facts_age_seconds, 4, 30)
    _assert_check(checks.quote_age_seconds["QLD.quote"], 13, 10, "failed")


def test_settle_then_place_links_separate_attempts(monkeypatch):
    p = Harness(monkeypatch)
    _configure(p, {"QLD": 0.1})
    first = p.run()
    _fill_buy(p)
    second = p.run()
    assert first.evidence and second.evidence and second.evidence.decision
    [old] = second.evidence.settlements
    assert old.attempt_id == first.evidence.orders[0].attempt_id
    assert old.status == "Filled" and Decimal(old.filled_quantity) == 1
    assert old.attempt_id != second.evidence.decision.attempt_id == second.evidence.orders[0].attempt_id
    assert second.submitted and not second.broker_terminal and not second.reconciled
    _assert_check(second.evidence.decision.pre_trade.daily_turnover_usd, 100, 300)
    _fill_buy(p)
    third = p.run()
    assert not third.submitted and third.broker_terminal and third.reconciled
    assert third.evidence and third.evidence.settlements[0].attempt_id == second.evidence.orders[0].attempt_id


def test_cancel_request_and_later_broker_terminal_are_distinct(monkeypatch):
    pilot = _start(monkeypatch)
    _tick(pilot, 301)
    request = pilot.run()
    assert request.evidence and request.evidence.cancel_calls == 1 and not request.broker_terminal
    pending = pilot.run()
    assert pending.evidence and pending.evidence.cancel_calls == 0 and not pending.reconciled
    _closed(pilot)
    receipt = pilot.run()
    assert receipt.evidence and receipt.broker_terminal and receipt.reconciled
    [link] = receipt.evidence.settlements
    assert link.attempt_id == pilot.ib.writes[0][1].orderRef
    assert link.status == "Cancelled" and Decimal(link.filled_quantity) == 0
