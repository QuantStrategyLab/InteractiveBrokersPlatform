"""Real QPK recovery across broker days, including each durable crash boundary."""

from dataclasses import replace
from datetime import timedelta
import json
from unittest.mock import Mock

import pytest
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard, _parse
from quant_platform_kit.risk.pilot_live_cap import parse_pilot_cap_record

from interactive_brokers_platform.application import v2_pilot_day_roll as roll
from interactive_brokers_platform.application.v2_pilot_baseline import REVIEW, load
from interactive_brokers_platform.application.v2_pilot_run_lease import PilotStore
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests import pilot_live_support as support
from tests.pilot_outcome_support import _broker_book
from tests.test_v2_pilot_config import CAP, LIMITS, NOW
from tests.test_v2_pilot_facts import DAY, fill, report

NEXT = DAY + timedelta(days=1)


def _harness(monkeypatch, paper=False, *, smoke_complete=False, max_loss="10"):
    expiry = "2026-12-12T00:00:00Z"
    record = json.loads(CAP)
    record["steps"][0]["max_loss"] = max_loss
    cap = json.dumps(record | dict(valid_until=expiry))
    monkeypatch.setattr(support, "CAP", cap)
    monkeypatch.setattr(support, "LIMITS", LIMITS | dict(
        valid_until=expiry, cap_record_digest=parse_pilot_cap_record(cap).digest, max_daily_loss_usd="5",
    ))
    return support.Harness(monkeypatch, paper=paper, smoke_complete=smoke_complete)


def _pilot(monkeypatch, paper=False):
    pilot = _harness(monkeypatch, paper, smoke_complete=True)
    pilot.initialize()
    return pilot


def _report(pilot, *, trades="", shares=0, cash="1000", nav="1000", closes=()):
    account = pilot.ns.account_id
    end = (DAY + timedelta(days=len(closes) - 1)).strftime("%Y%m%d") if closes else "20261208"
    equity = "".join(
        f'<EquitySummaryByReportDateInBase accountId="{account}" currency="USD" '
        f'reportDate="{DAY + timedelta(days=i):%Y%m%d}" total="{value}"/>'
        for i, value in enumerate(closes or [nav])
    )
    position = f'''<OpenPosition accountId="{account}" model="" assetCategory="STK" currency="USD"
        symbol="QLD" reportDate="{end}" position="{shares}" fifoPnlUnrealized="{closes[-1] - 1000 if closes else 0}" levelOfDetail="SUMMARY"/>'''
    rows = f'''<CashTransactions status="Final"/><CorporateActions status="Final"/>
        <Trades status="Final">{trades}</Trades><OpenPositions status="Final">{position if shares else ""}</OpenPositions>
        <EquitySummaryInBase status="Final">{equity}</EquitySummaryInBase>
        <CashReport status="Final"><CashReportCurrency accountId="{account}" model="" currency="USD"
        fromDate="20261206" toDate="{end}" endingCash="{cash}" endingSettledCash="{cash}"/></CashReport>'''
    raw = report(end=end, events=rows)
    return replace(raw, content=raw.content.replace(support.ACCOUNT.encode(), account.encode()))


def _next(pilot, flex=None, start=NOW + timedelta(days=1)):
    pilot.ib.now = start
    pilot.quote = replace(pilot.quote, event_time=start, trade_time=start)
    pilot.fuse.update(trade_date=start.date().isoformat(), generated_at=start.isoformat(),
                      valid_until=(start + timedelta(minutes=1)).isoformat())
    pilot.fuse["readback"].update(trade_date=start.date().isoformat())
    pilot.control["updated_at"] = start.isoformat()

    def tick():
        pilot.ib.now += timedelta(milliseconds=1)
        return support.sessions.datetime.fromisoformat(pilot.ib.now.isoformat())

    pilot.runtime = replace(pilot.runtime, read_flex=lambda: flex or _report(pilot), now=tick)


def _saved(pilot):
    saved, version = load(pilot.ns.baseline_state)
    assert saved
    return saved, version


def _assert_lease_refuses(pilot, run):
    held = pilot.objects[pilot.runtime.lease_state]
    assert json.loads(held)["state"] == "held"
    for _ in range(2):
        assert run().reasons == ("PILOT_RUN_LEASE_UNAVAILABLE",)
        assert pilot.objects[pilot.runtime.lease_state] == held


@pytest.mark.parametrize("paper", [True, False])
def test_first_entry_only_recovers_then_next_cycle_can_run(monkeypatch, paper):
    pilot = _pilot(monkeypatch, paper)
    prior = pilot.risk.read_state()
    old, _ = _saved(pilot)
    _next(pilot)
    calls = []
    recover = PilotReservationGuard.recover

    def verify(guard, *, facts, recovery):
        stored = guard.read_state()
        calls.append((facts, recovery, stored, _saved(pilot)))
        return recover(guard, facts=facts, recovery=recovery)

    monkeypatch.setattr(PilotReservationGuard, "recover", verify)
    entry = run_pilot_rehearsal if paper else support.run_pilot_live
    receipt = entry(signal_date=DAY, runtime=pilot.runtime)
    assert receipt.status == "completed", receipt.reasons
    assert not pilot.ib.writes and not pilot.ib.qualified
    [(facts, proof, stored, (staged, version))] = calls
    assert staged.baseline == old.baseline and staged.staged and version == 2
    evidence = receipt.evidence
    assert evidence and evidence.close_proofs == ((DAY, staged.staged.evidence_sha256),)
    assert list(vars(evidence.reconciliation).values()) == ["matched"] * 6
    assert evidence.unresolved == evidence.place_calls == evidence.cancel_calls == 0
    assert evidence.count_states["planned"] == "not_checked"
    assert staged.staged.old_watermark == proof.previous_watermark == prior.watermark
    assert facts.continuous_since == old.baseline.observed_at < prior.watermark
    assert proof.previous_review_version == stored.review_version > 0 and proof.gap_reconciled
    assert proof.previous_stop_sequence == stored.stop_sequence and proof.reviewed_at > stored.last_gap_at
    new, version = _saved(pilot)
    state = pilot.risk.read_state()
    assert state.trade_date == new.baseline.trade_date == NEXT and new.baseline.flex_through == DAY
    assert not state.review_required and not state.pending_observations and not new.staged and version == 3
    pilot.plan = replace(pilot.plan, orders=())
    assert entry(signal_date=DAY, runtime=pilot.runtime).status == "completed"
    assert _saved(pilot) == (new, version) and len(calls) == 1 and not pilot.ib.writes


def _timeout(monkeypatch, p, point):
    original = PilotStore.load
    failed = []

    def read(store):
        data, version = original(store)
        target = p.ns.baseline_state if point == "stage" else p.ns.capital_state
        if data and not failed and store._object_name == target.split("/", 3)[-1]:
            if (version == 2 if point == "stage" else _parse(data).trade_date > DAY):
                failed.append(version)
                raise TimeoutError
        return data, version

    monkeypatch.setattr(PilotStore, "load", read)
    return failed


def _trade(pilot, eid, price=50, commission="0"):
    return f'''<Trade accountId="{pilot.ns.account_id}" levelOfDetail="EXECUTION" ibExecID="{eid}"
        tradeDate="20261208" dateTime="20261208;100000" quantity="1" tradePrice="{price}" buySell="BUY"
        currency="USD" assetCategory="STK" symbol="QLD" ibCommission="{commission}"
        ibCommissionCurrency="USD" taxes="0"/>'''


@pytest.mark.parametrize("fault", ["none", "readback", "amount", "quantity", "commission", "id", "journal", "missing"])
def test_reconcile_every_settled_fill_before_pruning(monkeypatch, fault):
    pilot = _pilot(monkeypatch)
    assert pilot.run().status == "completed"
    _broker_book(pilot, 2)
    assert pilot.run().status == "completed"
    assert len(pilot.risk.read_state().fills) == 2
    trades = _trade(pilot, "fill-0") + _trade(pilot, "fill-1")
    changes = {"amount": ('tradePrice="50"', 'tradePrice="49"'), "quantity": ('quantity="1"', 'quantity="2"'),
               "id": ("fill-1", "external"), "commission": ('ibCommission="0"', 'ibCommission="-0.1"')}
    if fault in changes:
        trades = trades.replace(*changes[fault])
    if fault in ("journal", "missing"):
        pilot.runtime = replace(pilot.runtime, gateway_connected_since=lambda: NOW - timedelta(minutes=1))
        pilot.ib.reports = pilot.ib.executions
    if fault == "journal":
        pilot.ib.executions[0].execution.orderRef = "other"
    if fault == "missing":
        pilot.ib.executions.pop()
    _next(pilot, _report(pilot, shares=2, cash="900", trades=trades))
    if fault == "readback":
        pilot.ib.executions = []  # Flex and the journal still cover both pre-midnight fills.
        with monkeypatch.context() as patch:
            failed = _timeout(patch, pilot, "cap")
            assert pilot.run().reasons == (REVIEW,) and failed
        _assert_lease_refuses(pilot, pilot.run)
        saved, version = _saved(pilot)
        assert version == 2 and saved.staged
        _assert_pruned(pilot, saved.staged.candidate)
        assert len(pilot.ib.writes) == 1
        return
    result = pilot.run()
    state = pilot.risk.read_state()
    saved, version = _saved(pilot)
    if fault == "none":
        assert result.status == "completed", result.reasons
        assert version == 3
        _assert_pruned(pilot, saved.baseline)
    else:
        assert result.reasons == (REVIEW,) and state.trade_date == DAY and version == 1
        assert len(state.fills) == 2
    assert len(pilot.ib.writes) == 1


def _assert_pruned(pilot, baseline):
    state = pilot.risk.read_state()
    assert state.trade_date == NEXT and not state.fills
    assert baseline.positions == {"QLD": 2} and baseline.cash_usd == 900
    assert not baseline.execution_ids


@pytest.mark.parametrize("fault", ["external", "gap", "pending", "close", "flex_only", "cash_gap", "period", "basis"])
def test_no_stage_over_unexplained_prior_history(monkeypatch, fault):
    pilot = _pilot(monkeypatch, paper=True)
    if fault == "pending":
        assert run_pilot_rehearsal(signal_date=DAY, runtime=pilot.runtime).status == "completed"
    if fault == "external":
        # Even a net zero pair must not disappear at the 20:00 ET boundary.
        pilot.ib.reports = [fill("a", fee=0), fill("b", side="SLD", fee=0)]
    flex = _report(pilot, trades=_trade(pilot, "a") if fault == "flex_only" else "")
    if fault == "gap":
        flex = replace(flex, content=flex.content.replace(b'<Trades status="Final"></Trades>', b""))
    if fault == "cash_gap":
        flex = replace(flex, content=flex.content.replace(b'<CorporateActions status="Final"/>', b""))
    if fault == "period":
        flex = replace(flex, content=flex.content.replace(b"20261208", b"20261207"))
    if fault == "close":
        flex = _report(pilot, cash="999")
    if fault == "basis":
        pilot.ib.values["NetLiquidation"].value = "998"
    before = pilot.risk._store.load(), _saved(pilot)
    _next(pilot, flex)
    assert run_pilot_rehearsal(signal_date=DAY, runtime=pilot.runtime).reasons == (REVIEW,)
    assert (pilot.risk._store.load(), _saved(pilot)) == before


@pytest.mark.parametrize("crash", ["staged", "recovered", "marker", "recovered_gap", "missing_stage"])
def test_interrupted_roll_holds_lease_without_replaying_or_clearing_target_marker(monkeypatch, crash):
    pilot = _pilot(monkeypatch)
    _next(pilot)
    with monkeypatch.context() as patch:
        target = {"staged": (roll, "_recover_day"), "marker": (PilotReservationGuard, "_prepare_commit")}
        obj, method = target.get(crash, (roll, "_confirmed"))
        patch.setattr(obj, method, Mock(side_effect=SystemExit))
        with pytest.raises(SystemExit):
            pilot.run()
    staged, version = _saved(pilot)
    assert version == 2 and staged.staged and staged.baseline.trade_date == DAY
    if crash == "recovered_gap":
        pilot.risk.record_observation_gap()
    if crash == "missing_stage":
        pilot.seed_baseline()
    before = _saved(pilot), pilot.risk._store.load()
    recovery = Mock()
    if crash != "staged":
        monkeypatch.setattr(PilotReservationGuard, "recover", recovery)
    _assert_lease_refuses(pilot, pilot.run)
    assert before == (_saved(pilot), pilot.risk._store.load())
    recovery.assert_not_called()
    assert not pilot.ib.writes


@pytest.mark.parametrize("timeout", [True, False])
def test_recover_failure_and_normal_return_without_roll_both_block(monkeypatch, timeout):
    pilot = _pilot(monkeypatch, paper=True)
    _next(pilot)
    failing = Mock(side_effect=TimeoutError) if timeout else Mock(return_value=Mock(reasons=()))
    monkeypatch.setattr(PilotReservationGuard, "recover", failing)

    def run():
        return run_pilot_rehearsal(signal_date=DAY, runtime=pilot.runtime)

    receipt = run()
    assert receipt.reasons == (REVIEW,)
    assert receipt.evidence and list(vars(receipt.evidence.reconciliation).values()) == ["matched"] * 6
    saved, version = _saved(pilot)
    assert saved.staged and version == 2 and pilot.risk.read_state().trade_date == DAY
    pilot.ib.reports = [fill()]
    _assert_lease_refuses(pilot, run)
    assert failing.call_count == 1 and not pilot.ib.writes and not pilot.ib.qualified


def test_publish_generation_conflict_retries_only_publication(monkeypatch):
    pilot = _pilot(monkeypatch)
    _next(pilot)
    store = GcsPilotCapStateStore(pilot.ns.baseline_state)
    save = roll.save

    def conflict(uri, state, version, guard):
        if not state.staged:
            prior, current = _saved(pilot)
            assert store.compare_and_set(prior.dump(), current)
        return save(uri, state, version, guard)

    with monkeypatch.context() as patch:
        patch.setattr(roll, "save", conflict)
        assert pilot.run().reasons == (REVIEW,)
    assert json.loads(pilot.objects[pilot.runtime.lease_state])["state"] == "released"
    assert pilot.risk.read_state().trade_date == NEXT and _saved(pilot)[0].staged
    monkeypatch.setattr(PilotReservationGuard, "recover", recovery := Mock())
    assert pilot.run().status == "completed"
    saved, version = _saved(pilot)
    assert version == 4 and saved.baseline.trade_date == NEXT and not saved.staged
    recovery.assert_not_called()
    assert not pilot.ib.writes


def test_commissions_and_realized_offset_come_from_close_not_current_nav(monkeypatch):
    from decimal import Decimal

    pilot = _pilot(monkeypatch)
    assert pilot.run().status == "completed"
    _broker_book(pilot, 2)
    for row in pilot.ib.executions:
        row.commissionReport.commission = 0.25
    values = pilot.ib.values
    values["TotalCashValue"].value = "899.50"
    values["RealizedPnL"].value = "-0.50"
    values["NetLiquidation"].value = "999.50"
    assert pilot.run().status == "completed"
    trades = "".join(_trade(pilot, f"fill-{i}", commission="-0.25") for i in range(2))
    _next(pilot, _report(pilot, trades=trades, shares=2, cash="899.50", nav="999.50"))
    values["RealizedPnL"].value = "0"
    values["UnrealizedPnL"].value = "2"
    values["NetLiquidation"].value = "1001.50"
    assert pilot.run().status == "completed"
    new = _saved(pilot)[0].baseline
    assert new.cash_usd == Decimal("899.50") and new.realized_offset_usd == Decimal("-0.50")
    assert new.day_start_nav_usd == pilot.risk.read_state().day_start_nav_usd == Decimal("999.50")
    assert len(pilot.ib.writes) == 1


@pytest.mark.parametrize("lock", ["daily", "cumulative", "review"])
def test_loss_at_1555_only_daily_recovers_at_1000_before_1005_buy(monkeypatch, lock):
    from tests.test_v2_pre_submit_guard import _clear_marker, _healthy_observations

    pilot = _harness(monkeypatch, smoke_complete=True)
    pilot.runtime = replace(pilot.runtime, max_observation_gap=timedelta(minutes=10))
    afternoon = NOW.replace(hour=20, minute=55)
    _next(pilot, pilot.runtime.read_flex(), afternoon)
    pilot.initialize()
    loss = 10 if lock == "cumulative" else 5
    pilot.ib.values["NetLiquidation"].value = str(1000 - loss)
    pilot.ib.values["UnrealizedPnL"].value = str(-loss)
    assert pilot.run().status == "blocked"
    if lock == "review":
        pilot.risk.record_observation_gap()
    prior = pilot.risk.read_state()
    assert prior.daily_latched_at is not None
    assert prior.daily_latched_at.replace(microsecond=0) == afternoon
    assert bool(prior.max_loss_latched_at) == (lock == "cumulative")
    assert prior.review_required == (lock == "review")
    pilot.ib.values["NetLiquidation"].value = "1000"
    pilot.ib.values["UnrealizedPnL"].value = "0"
    morning = NOW + timedelta(days=1)
    _next(pilot, start=morning)
    permit = pilot.control.copy()
    with monkeypatch.context() as patch:
        patch.setattr(PilotReservationGuard, "reserve_order", reserve := Mock(side_effect=AssertionError))
        result = pilot.run()
        reserve.assert_not_called()
    assert not pilot.ib.writes and not pilot.ib.cancels and pilot.control == permit
    state = pilot.risk.read_state()
    if lock != "daily":
        assert json.loads(pilot.objects[pilot.runtime.lease_state])["state"] == "released"
        assert result.reasons == (REVIEW,) and state == prior and _saved(pilot)[1] == 1
        return
    assert result.status == "completed" and result.evidence is not None
    assert result.evidence.close_proofs[0][0] == DAY
    assert state.trade_date == NEXT and not state.daily_latched_at and not state.daily_latched_on
    assert not state.pending and not state.review_required
    later = morning + timedelta(minutes=5)
    _next(pilot, start=later)
    pilot.heartbeats = _healthy_observations(later)
    pilot.halt = _clear_marker(later)
    receipt = pilot.run()
    assert receipt.status == "completed", receipt.reasons
    assert [order.action for _, order in pilot.ib.writes] == ["BUY"]


@pytest.mark.parametrize("latched_on", [DAY, NEXT, NEXT + timedelta(days=1)])
def test_only_the_stored_days_lock_can_enter_day_recovery(monkeypatch, latched_on):
    state = replace(_pilot(monkeypatch).risk.read_state(), daily_latched_at=NOW, daily_latched_on=latched_on)
    with pytest.raises(ValueError, match=REVIEW):
        roll._unencumbered(state, NEXT)
    if latched_on == DAY:
        roll._unencumbered(state, NEXT, rolling=True)
    else:
        with pytest.raises(ValueError, match=REVIEW):
            roll._unencumbered(state, NEXT, rolling=True)
