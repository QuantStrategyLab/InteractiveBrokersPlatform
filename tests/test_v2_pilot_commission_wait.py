"""Fills without a commission report are read again, a bounded number of times, before facts are built."""

from dataclasses import replace
from datetime import timedelta
import json
from types import SimpleNamespace

import pytest

from interactive_brokers_platform.application import v2_pilot_fuse as fuse
from interactive_brokers_platform.entrypoints.v2_pilot_live import run_pilot_live
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests.pilot_live_support import Harness
from tests.pilot_outcome_support import _broker_book
from tests.test_v2_pilot_live_working_settlement import _breach, _count_reserves, _tick
from tests.test_v2_pilot_config import ACCOUNT, NOW, config
from tests.test_v2_pilot_facts import STOCK, DAY, FakeIB, Row, collect, fill, make_guard

PENDING = "PILOT_FACTS_INCOMPLETE"
REVIEW = "PILOT_RECONCILIATION_REQUIRED"
EVIDENCE = "PILOT_LOSS_EVIDENCE_STOP"


@pytest.fixture
def live(monkeypatch):
    fixture = Harness(monkeypatch, smoke_complete=True)
    fixture.initialize()
    return fixture


def _submitted(live):
    assert run_pilot_live(signal_date=DAY - timedelta(days=1), runtime=live.runtime).status == "completed"
    [item] = live.risk.read_state().pending
    return item


def _unreported(live):
    _broker_book(live, 2)
    live.ib.executions[1].commissionReport = Row(execId="")


def _deliver(live):
    live.ib.executions[1].commissionReport = Row(execId="fill-1", currency="USD", commission=0)


def _sleeper(live, arrives_on=None, after=None):
    """The injected sleep advances the simulated clock and its evidence, as time does in a real wait."""
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        _tick(live, seconds)
        if arrives_on is not None and len(sleeps) >= arrives_on:
            _deliver(live)
        if after:
            after(len(sleeps))

    live.runtime = replace(live.runtime, sleep=sleep)
    return sleeps


@pytest.mark.parametrize("arrives_on", [1, 2])
def test_commission_arriving_within_the_window_settles_without_review(live, arrives_on):
    item = _submitted(live)
    _unreported(live)
    sleeps = _sleeper(live, arrives_on)
    receipt = live.run()
    assert receipt.status == "completed", receipt.reasons
    state = live.risk.read_state()
    assert not state.pending and not state.review_required and state.filled_turnover_usd == 100
    assert len(sleeps) == arrives_on and sum(sleeps) <= 60 * arrives_on / 2
    assert live.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "TERMINAL"


def test_commission_arriving_after_the_window_keeps_the_existing_evidence_stop_path(live):
    item = _submitted(live)
    _unreported(live)
    sleeps = _sleeper(live)
    receipt = live.run()
    assert receipt.status == "blocked" and REVIEW in receipt.reasons
    assert sleeps == [30.0, 30.0]  # three reads over the configured 60 seconds, no more
    state = live.risk.read_state()
    assert state.pending == (item,) and state.review_required and len(live.ib.writes) == 1
    assert state.loss_evidence_stopped_at is not None
    # A report after the window meets the existing evidence-stop recovery, unchanged by this wait.
    _deliver(live)
    later = live.run()
    assert later.status == "completed" and not live.risk.read_state().review_required


def test_the_wait_is_configurable_and_never_fewer_than_three_reads(live):
    _submitted(live)
    _unreported(live)
    sleeps = _sleeper(live)
    live.runtime = replace(live.runtime, commission_wait_seconds=10.0, commission_reads=1)
    live.run()
    assert sleeps == [5.0, 5.0]
    sleeps.clear()
    live.runtime = replace(live.runtime, commission_wait_seconds=90.0, commission_reads=5)
    live.run()
    assert sleeps == [22.5] * 4


def test_nothing_waits_when_every_commission_is_reported(live):
    _submitted(live)
    _broker_book(live, 2)
    sleeps = _sleeper(live)
    assert live.run().status == "completed" and sleeps == []


@pytest.mark.parametrize("failure", ["timeout", "commission_only"])
def test_a_failed_or_unstable_second_book_read_keeps_the_trusted_loss(tmp_path, failure):
    ib = FakeIB()
    clock = NOW
    guard = make_guard(tmp_path, lambda: clock)
    assert not guard.initialize(approval_id=config().limits.approval_id, facts=collect(ib).risk).reasons
    clock += timedelta(seconds=1)
    ib.positions = [Row(account=ACCOUNT, contract=STOCK, position=1, avgCost=50)]
    ib.executions = [fill()]
    ib.values["NetLiquidation"].value = "940"
    ib.values["RealizedPnL"].value = "-60"
    original, calls = ib.reqExecutions, []

    def read(request):
        rows = original(request)
        calls.append(1)
        if len(calls) == 2:
            if failure == "timeout":
                raise TimeoutError("executions")
            rows[0].commissionReport = Row(execId="exec-a", currency="USD", commission=0.5)
        return rows

    ib.reqExecutions = read
    facts = collect(ib, now=clock).risk
    assert not facts.loss.reconciled and facts.loss.nav_usd == 940
    result = guard.observe_pilot_risk(facts=facts)
    assert {"PILOT_DAILY_LOSS_LATCHED", "MAX_LOSS_REACHED", EVIDENCE} <= set(result.reasons)
    state = guard.read_state()
    assert state.daily_latched_at and state.max_loss_latched_at


def _second_read(live, how):
    """The first executions read is as it was; the second one times out or only reports a commission."""
    original, calls = live.ib.reqExecutions, []

    def read(request):
        calls.append(1)
        if len(calls) == 2 and how == "timeout":
            raise TimeoutError("executions")
        rows = original(request)
        if len(calls) == 2 and how == "commission_only":
            _deliver(live)
        return rows

    live.ib.reqExecutions = read


@pytest.mark.parametrize("how", ["timeout", "commission_only", "stable"])
def test_a_loss_seen_before_the_commission_arrives_stays_latched_after_recovery(live, how):
    item = _submitted(live)
    _unreported(live)
    _breach(live)
    _second_read(live, how)

    def recovered(count):
        _breach(live, "1000", "0")
        _deliver(live)

    _sleeper(live, after=recovered)
    _tick(live, 30)
    receipt = live.run()
    # The historic breach stays latched; settling the already submitted order is allowed under a loss lock.
    assert receipt.status == "completed", receipt.reasons
    state = live.risk.read_state()
    assert state.daily_latched_at and state.max_loss_latched_at
    assert not state.pending and len(live.ib.writes) == 1
    assert live.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "TERMINAL"


@pytest.mark.parametrize("since_last,arrives_on", [(61, 2), (95, 1)])
def test_a_wait_inside_the_window_is_not_an_observation_gap(live, since_last, arrives_on):
    item = _submitted(live)
    _unreported(live)
    _tick(live, since_last)
    sleeps = _sleeper(live, arrives_on)
    receipt = live.run()
    assert receipt.status == "completed", receipt.reasons
    state = live.risk.read_state()
    assert not state.pending and not state.review_required and state.last_gap_at is None
    assert sum(sleeps) == 30 * arrives_on
    assert live.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "TERMINAL"


def _publish_fuse(pilot):
    r = pilot.runtime
    deployment = SimpleNamespace(namespace=r.namespace, binding=r.binding, fuse_spec_digest=r.fuse.spec_digest,
                                 max_observation_gap=r.max_observation_gap)
    wiring = SimpleNamespace(deployment=deployment, read_document=r.read_document)
    now = r.now()
    document = fuse._document(wiring, r.approved().limits, now, DAY, "regular", now + timedelta(seconds=60))
    pilot.fuse = json.loads(document)
    assert pilot.fuse["loss_breakers_armed"], pilot.fuse.get("reason")
    return pilot.fuse["readback"]["fuse_level"]


def _assert_l1_settlement(pilot, receipt, item, breach):
    assert receipt.reconciled and receipt.reasons == ("FUSE_ORDERS_BLOCKED",)
    [settled] = receipt.evidence.settlements
    assert settled.attempt_id == item.attempt_id and settled.status == "Filled"
    assert receipt.evidence.reserved == receipt.evidence.place_calls == receipt.evidence.cancel_calls == 0
    state = pilot.risk.read_state()
    assert not state.pending and not state.review_required and state.loss_evidence_stopped_at is None
    assert state.filled_turnover_usd == 50
    assert bool(state.daily_latched_at) == bool(state.max_loss_latched_at) == breach


@pytest.mark.parametrize("paper", [True, False], ids=["paper", "live"])
@pytest.mark.parametrize("breach,level,status", [(False, "L0", "completed"), (True, "L1", "blocked")])
def test_late_commission_settles_once_before_l1_blocks_the_next_child(monkeypatch, paper, breach, level, status):
    from tests.test_v2_pilot_per_call import _call, _configure, _fill_buy
    from tests.test_v2_pilot_requote import _restart, _tick as advance

    pilot = Harness(monkeypatch, paper=paper)
    source = pilot.runtime.fuse
    source.spec_digest, source.producer_version = "a" * 64, fuse.PRODUCER_VERSION
    pilot.fuse.update(spec_digest=source.spec_digest, producer_version=source.producer_version)
    pilot.fuse["readback"]["spec_digest"] = source.spec_digest
    _configure(pilot, {"QLD": 0.1})
    entry = run_pilot_rehearsal if paper else run_pilot_live
    _call(pilot, 1, smoke=True)
    [item] = pilot.risk.read_state().pending
    grants = _count_reserves(monkeypatch)
    _fill_buy(pilot)
    [row] = pilot.ib.executions
    report, row.commissionReport = row.commissionReport, Row(execId="")
    if breach:
        _breach(pilot)
    sleeps = _sleeper(pilot)
    assert REVIEW in entry(signal_date=DAY, runtime=pilot.runtime).reasons
    assert sleeps == [30, 30] and pilot.risk.read_state().loss_evidence_stopped_at
    _restart(pilot)
    assert _publish_fuse(pilot) == "L1"
    row.commissionReport = report
    _breach(pilot, "1000", "0")
    receipt = entry(signal_date=DAY, runtime=pilot.runtime)
    _assert_l1_settlement(pilot, receipt, item, breach)
    assert not grants and len(pilot.ib.writes) == 1
    advance(pilot, 1)
    assert _publish_fuse(pilot) == level
    again = entry(signal_date=DAY, runtime=pilot.runtime)
    assert not again.evidence.settlements
    assert again.status == status
    assert len(grants) == int(not breach)
    assert len(pilot.ib.writes) == 1 + len(grants)
