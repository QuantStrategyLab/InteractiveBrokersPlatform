"""A measured loss survives a new guard, a rebound and a change of trading day."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
import json
from unittest.mock import Mock, patch

import pytest
from ib_insync import Position, Stock
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common._pilot_observation_marker import Observation
from quant_platform_kit.common.execution_state import AccountSubmissionError
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard, _parse
from quant_platform_kit.risk.pilot_live_cap import parse_pilot_cap_record

from interactive_brokers_platform.application import v2_pilot_day_roll as roll
from interactive_brokers_platform.application import v2_pilot_settlement as settlement
from interactive_brokers_platform.application import v2_pilot_signal_state as signals
from interactive_brokers_platform.application.v2_pilot_baseline import REVIEW
from interactive_brokers_platform.application.v2_pilot_bound_guard import _BoundGuard
from interactive_brokers_platform.application.v2_pilot_live_factory import _PilotCycle
from interactive_brokers_platform.application.v2_pilot_registration import capture, register
from interactive_brokers_platform.application.v2_pilot_wiring_config import REGISTRATION
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests import pilot_live_support as support
from tests.test_v2_pilot_config import CAP, LIMITS
from tests.test_v2_pilot_day_roll import _next, _report, _saved
from tests.test_v2_pilot_facts import report
from tests.test_v2_pilot_live_working_settlement import _count_reserves
from tests.test_v2_pilot_registration import _cap
from tests.test_v2_pilot_signals import OPEN, SIGNAL, _history
from tests.test_v2_pre_submit_guard import _clear_marker, _healthy_observations

LOCKS = {"MAX_LOSS_REACHED", "PILOT_DAILY_LOSS_LATCHED"}
UNAVAILABLE = ("PILOT_RUN_LEASE_UNAVAILABLE",)
START = OPEN - timedelta(days=1) + timedelta(hours=5, minutes=50)


def _registered(monkeypatch, paper=False):
    _history(monkeypatch)
    signed = "2026-11-27T00:00:00Z"
    cap = json.loads(CAP)
    cap["steps"][0].update(max_capital="10000", max_loss="25")
    document = json.dumps(cap | dict(signed_at=signed))
    universe = LIMITS["execution_universe"] | {"GLDM": dict(signal_symbol="GLD", con_id=125, primary_exchange="TEST")}
    monkeypatch.setattr(support, "CAP", document)
    monkeypatch.setattr(support, "LIMITS", LIMITS | dict(
        signed_at=signed, cap_record_digest=parse_pilot_cap_record(document).digest, initial_nav_usd="10000",
        allowed_symbols=["QLD", "GLDM"], max_positions=2, execution_universe=universe,
        nominal_caps={"QLD": 0.3, "GLDM": 0.3}, product_leverage_factors={"QLD": 2, "GLDM": 1},
        max_position_usd_by_symbol={"QLD": "3000", "GLDM": "3000"},
    ))
    monkeypatch.setattr(support, "NOW", START)
    monkeypatch.setattr(support.TradingIB, "now", START)
    p = support.Harness(monkeypatch, paper=paper)
    p.ib.positions = [Position(p.ns.account_id, Stock("QLD", "SMART", "USD"), 30, 50)]
    for tag in ("TotalCashValue", "SettledCash"):
        p.ib.values[tag].value = "8500"
    p.ib.values["NetLiquidation"].value = "10000"
    prior = report(end="20261127")
    xml = prior.content.replace(b"20261206", b"20261126").replace(support.ACCOUNT.encode(), p.ns.account_id.encode())
    p.runtime = replace(p.runtime, read_flex=lambda: replace(prior, content=xml), max_observation_gap=timedelta(seconds=420))
    text = capture(p.runtime, support.initial_signal(SIGNAL, 10000.0))
    p.docs[REGISTRATION] = text
    p.runtime = replace(p.runtime, registration_sha256=sha256(text.encode()).hexdigest())
    assert register(p.runtime).status == "completed"
    weights = {"QLD": Decimal("0.15"), "GLDM": Decimal("0.10")}
    p.plan = replace(p.plan, frozen_targets=weights, targets=weights, orders=(replace(p.order, symbol="GLDM"),))
    return p


def _run(p, seconds, *, loss=False, diverging_close=False):
    now = OPEN + timedelta(seconds=seconds)
    flex = _report(p, shares=30, cash="8500", nav="9999.70" if diverging_close else "10000")
    content = flex.content.replace(b"20261206", b"20261126").replace(b"20261208", b"20261130")
    if diverging_close:
        content = content.replace(b'fifoPnlUnrealized="0"', b'fifoPnlUnrealized="-0.30"')
    prior = now.date() == SIGNAL
    _next(p, p.runtime.read_flex() if prior else replace(flex, content=content), now)
    nav, pnl, ask = ("9970", "-30", 49) if loss else ("10000", "0", 50)
    if diverging_close:
        nav, pnl, ask = "9979.90", "-20.10", 49.33
    p.ib.values["NetLiquidation"].value = nav
    p.ib.values["UnrealizedPnL"].value = pnl
    p.quote = replace(p.quote, bid=ask - .01, ask=ask, trade_price=ask)
    p.heartbeats = _healthy_observations(now)
    p.halt = _clear_marker(now)
    entry = run_pilot_rehearsal if p.runtime.paper_approval else support.run_pilot_live
    return entry(signal_date=SIGNAL - timedelta(days=3) if prior else SIGNAL, runtime=p.runtime)


def _assert_held(p, seconds):
    held = p.objects[p.runtime.lease_state]
    assert json.loads(held)["state"] == "held"
    assert _run(p, seconds).reasons == _run(p, seconds + 300).reasons == UNAVAILABLE
    assert p.objects[p.runtime.lease_state] == held and not p.ib.writes


@pytest.mark.parametrize("paper", [False, True])
def test_healthy_roll_allows_the_next_buy(monkeypatch, paper):
    p = _registered(monkeypatch, paper)
    assert _run(p, 0).status == "completed" and not p.ib.writes
    state = _parse(_cap(p)[0])
    assert not state.daily_latched_at and not state.max_loss_latched_at
    receipt = _run(p, 300)
    assert receipt.status == "completed", receipt.reasons
    assert [(c.symbol, o.action, o.totalQuantity) for c, o in p.ib.writes] == [("GLDM", "BUY", 1)]


@pytest.mark.parametrize("paper", [False, True])
@pytest.mark.parametrize("breach", ["roll", "ordinary"])
def test_rebound_at_next_scheduler_call(monkeypatch, paper, breach):
    p = _registered(monkeypatch, paper)
    assert _run(p, 0, loss=breach == "roll").status == "completed"
    assert not p.ib.writes
    if breach == "ordinary":
        assert _run(p, 300, loss=True).status == "blocked"
    state = _parse(_cap(p)[0])
    assert json.loads(p.objects[p.runtime.lease_state])["state"] == "released"
    assert state.daily_latched_at and state.max_loss_latched_at and not state.review_required
    assert LOCKS <= set(_run(p, 600 if breach == "ordinary" else 300).reasons)
    assert not p.ib.writes


@pytest.mark.parametrize("point", ["marker", "result", "overnight"])
def test_unconfirmed_stop_holds_across_rebound(monkeypatch, point):
    p = _registered(monkeypatch)
    if point != "overnight":
        assert _run(p, 190).status == "completed"
    cas = GcsPilotCapStateStore.compare_and_set
    attempted = []

    def fail(store, document, version):
        state = _parse(document)
        if point != "marker" and state.pending_observations and not state.daily_latched_at:
            return cas(store, document, version)
        raise TimeoutError

    def refuse(uri, data, content_type):
        attempted.append(json.loads(data))
        raise TimeoutError

    with monkeypatch.context() as fault:
        fault.setattr(GcsPilotCapStateStore, "compare_and_set", fail)
        fault.setattr(p.objects, "create_text", refuse)
        seconds = (START - OPEN).total_seconds() + 300 if point == "overnight" else 300
        result = _run(p, seconds, loss=True)
    assert result.status == "blocked"
    assert {"PILOT_RESERVATION_UNCERTAIN", "PILOT_RECONCILIATION_REQUIRED"} <= set(result.reasons)
    [stop] = attempted
    assert stop["kind"] == "PILOT_RISK_STOP" and stop["data"]["daily"] and stop["data"]["cumulative"]
    assert list(map(Decimal, stop["data"]["losses"])) == [30, 30]
    assert bool(_parse(_cap(p)[0]).pending_observations) == (point != "marker")
    _assert_held(p, 0 if point == "overnight" else 600)


@pytest.mark.parametrize("marker", [True, False])
def test_writer_read_failure_before_observation_cas_keeps_lease(monkeypatch, marker):
    p = _registered(monkeypatch)
    assert _run(p, 190).status == "completed"
    save = _BoundGuard._save

    def interrupt(guard, state, version, **kwargs):
        if bool(state.pending_observations) == marker:
            monkeypatch.setattr(_BoundGuard, "_save", save)
            with patch.object(type(guard.session), "require_writer_authority", side_effect=AccountSubmissionError):
                return save(guard, state, version, **kwargs)
        return save(guard, state, version, **kwargs)

    monkeypatch.setattr(_BoundGuard, "_save", interrupt)
    assert _run(p, 300, loss=True).reasons == ("PILOT_WRITER_AUTHORITY_UNAVAILABLE",)
    _assert_held(p, 600)


def test_state_read_failure_between_snapshot_and_observation_keeps_lease(monkeypatch):
    p = _registered(monkeypatch)
    assert _run(p, 190).status == "completed"
    scan = settlement._scan_pending

    def after_scan(guard, *args):
        result = scan(guard, *args)
        monkeypatch.setattr(guard, "read_state", Mock(side_effect=PilotCapRejected("STATE_UNAVAILABLE")))
        return result

    monkeypatch.setattr(settlement, "_scan_pending", after_scan)
    assert _run(p, 300, loss=True).reasons == ("STATE_UNAVAILABLE",)
    _assert_held(p, 600)


def test_process_interruption_at_first_marker_keeps_lease_overnight(monkeypatch):
    p = _registered(monkeypatch)
    with monkeypatch.context() as fault:
        fault.setattr(GcsPilotCapStateStore, "compare_and_set", Mock(side_effect=SystemExit))
        with pytest.raises(SystemExit):
            _run(p, (START - OPEN).total_seconds() + 300, loss=True)
    assert not _parse(_cap(p)[0]).pending_observations
    _assert_held(p, 0)


def test_confirmed_fallback_journal_blocks_buy_without_holding_lease(monkeypatch):
    p = _registered(monkeypatch)
    assert _run(p, 190).status == "completed"
    with monkeypatch.context() as fault:
        fault.setattr(GcsPilotCapStateStore, "compare_and_set", Mock(side_effect=TimeoutError))
        assert _run(p, 300, loss=True).status == "blocked"
    assert json.loads(p.objects[p.runtime.lease_state])["state"] == "released"
    assert _run(p, 600).reasons == ("PILOT_RECONCILIATION_REQUIRED",)
    state = _parse(_cap(p)[0])
    assert state.daily_latched_at and state.max_loss_latched_at and state.review_required
    assert not p.ib.writes


def test_unconfirmed_review_after_placement_preserves_unknown(monkeypatch):
    p = support.Harness(monkeypatch)
    p.initialize()

    def interrupted(cycle, trade):
        monkeypatch.setattr(GcsPilotCapStateStore, "compare_and_set", Mock(side_effect=TimeoutError))
        stop = Mock(side_effect=TimeoutError)
        monkeypatch.setattr(type(cycle.risk.session), "_record_pilot_stop", stop)
        cycle.risk.record_observation_gap()

    monkeypatch.setattr(_PilotCycle, "_await_ack", interrupted)
    receipt = p.run()
    assert receipt.status == "unknown" and "PILOT_RECONCILIATION_REQUIRED" in receipt.reasons
    assert json.loads(p.objects[p.runtime.lease_state])["state"] == "held"
    assert p.run().reasons == UNAVAILABLE
    assert len(p.ib.writes) == len(p.risk.read_state().pending) == 1


@pytest.mark.parametrize("same_day", [False, True])
@pytest.mark.parametrize("folded", [False, True])
def test_old_unprocessed_observation_stops_before_day_recovery(monkeypatch, folded, same_day):
    p = _registered(monkeypatch)
    raw, version = _cap(p)
    state = _parse(raw)
    if folded:
        state = replace(state, blocked_days=(SIGNAL,))
    else:
        state = replace(state, pending_observations=(Observation("original", SIGNAL),))
    assert GcsPilotCapStateStore(p.ns.capital_state).compare_and_set(state._dump(), version)
    before = _cap(p), _saved(p)
    seconds = (START - OPEN).total_seconds() + 300 if same_day else 0
    assert _run(p, seconds).reasons == (REVIEW,)
    _assert_held(p, seconds + 300)
    assert before == (_cap(p), _saved(p))


def test_roll_interrupted_as_loss_calculation_returns_keeps_lease(monkeypatch):
    p = _registered(monkeypatch)
    evaluate = _BoundGuard._evaluate_loss
    measured = []

    def interrupt(guard, facts, now, state):
        result = evaluate(guard, facts, now, state)
        if isinstance(facts, roll.FlexCloseFacts):
            return result
        measured.append(set(result[0].reasons))
        raise SystemExit

    with monkeypatch.context() as fault:
        fault.setattr(_BoundGuard, "_evaluate_loss", interrupt)
        with pytest.raises(SystemExit):
            _run(p, 0, loss=True)
    assert measured == [LOCKS] and _saved(p)[0].staged
    _assert_held(p, 300)


@pytest.mark.parametrize("point", ["_recover_day", "_confirmed", "observe_pilot_risk"])
def test_interrupted_roll_cannot_replace_unprocessed_breach(monkeypatch, point):
    p = _registered(monkeypatch)
    with monkeypatch.context() as fault:
        target = PilotReservationGuard if point == "observe_pilot_risk" else roll
        fault.setattr(target, point, Mock(side_effect=SystemExit))
        with pytest.raises(SystemExit):
            _run(p, 0, loss=True)
    assert _saved(p)[0].staged
    _assert_held(p, 300)


def test_interrupted_publication_resumes_with_both_locks(monkeypatch):
    p = _registered(monkeypatch)
    with monkeypatch.context() as fault:
        fault.setattr(roll, "roll_signal", Mock(side_effect=TimeoutError))
        assert _run(p, 0, loss=True).reasons == (REVIEW,)
    assert _saved(p)[0].staged
    assert _run(p, 300).status == "completed"
    assert LOCKS <= set(_run(p, 600).reasons)
    assert not p.ib.writes


def test_roll_coverage_interruption_precedes_quotes_and_account_sample(monkeypatch):
    from interactive_brokers_platform.application import v2_pilot_measurement as measurement

    p = _registered(monkeypatch)
    before = _saved(p), _cap(p)
    with monkeypatch.context() as fault:
        opened, sampled = Mock(), Mock()
        fault.setattr(support.PilotRuntime, "open_quotes", opened)
        fault.setattr(measurement, "_read_account", sampled)
        fault.setattr(measurement, "execution_coverage", Mock(side_effect=SystemExit))
        with pytest.raises(SystemExit):
            _run(p, 0, loss=True)
    opened.assert_not_called()
    sampled.assert_not_called()
    assert before == (_saved(p), _cap(p)) and not p.ib.writes
    assert json.loads(p.objects[p.runtime.lease_state])["state"] == "released"


@pytest.mark.parametrize("point", ["stable_book", "closing_baselines"])
def test_roll_failure_after_the_account_sample_keeps_lease(monkeypatch, point):
    # Interrupt after the account refresh, before the observation can be recorded.
    from interactive_brokers_platform.application import v2_pilot_measurement as measurement

    p = _registered(monkeypatch)
    before = p.ib.refreshes
    with monkeypatch.context() as fault:
        target = measurement if point == "stable_book" else roll
        fault.setattr(target, point, Mock(side_effect=SystemExit))
        with pytest.raises(SystemExit):
            _run(p, 0, loss=True)
    assert p.ib.refreshes > before
    _assert_held(p, 300)


@pytest.mark.parametrize("paper", [False, True])
def test_roll_interrupted_as_the_account_read_returns_keeps_lease(monkeypatch, paper):
    # z120 R1 round 2: an interrupt right after the stable account read, before
    # any later step, must not release the lease.
    from interactive_brokers_platform.application import v2_pilot_measurement as measurement

    p = _registered(monkeypatch, paper)
    read = measurement._read_account

    def interrupt(*args, **kwargs):
        read(*args, **kwargs)
        raise SystemExit

    with monkeypatch.context() as fault:
        fault.setattr(measurement, "_read_account", interrupt)
        with pytest.raises(SystemExit):
            _run(p, 0, loss=True)
    _assert_held(p, 300)


@pytest.mark.parametrize("paper", [False, True])
def test_confirmed_roll_retry_with_diverging_close_keeps_lease(monkeypatch, paper):
    p = _registered(monkeypatch, paper)
    grants = _count_reserves(monkeypatch)
    with patch.object(signals, "load_signal", side_effect=TimeoutError):
        assert _run(p, 190).reasons == (REVIEW,)
    assert json.loads(p.objects[p.runtime.lease_state])["state"] == "released"
    saved, cap = _saved(p), _cap(p)
    assert saved[0].staged.candidate.day_start_nav_usd == _parse(cap[0]).day_start_nav_usd == 10000
    with patch.object(roll, "reconcile_close", wraps=roll.reconcile_close) as reconcile:
        assert _run(p, 300, diverging_close=True).reasons == (REVIEW,)
    assert reconcile.call_args.args[-1].day_start_nav_usd == Decimal("9999.70")
    assert (_saved(p), _cap(p)) == (saved, cap)
    _assert_held(p, 600)
    assert not grants


@pytest.mark.parametrize("paper", [False, True])
@pytest.mark.parametrize("failure", ["slow", "timeout"])
def test_first_roll_with_diverging_close_keeps_lease_before_staging(monkeypatch, paper, failure):
    p = _registered(monkeypatch, paper)
    grants = _count_reserves(monkeypatch)
    before = _saved(p), _cap(p)
    assert not before[0][0].staged
    step = roll._step
    samples = []
    checks = []

    def interrupt(r, config, guard, m, saved, version, candidate, facts, journal, **kwargs):
        read = guard.read_state

        def delayed_read():
            samples.append((facts.loss.day_start_nav_usd, facts.loss.nav_usd))
            if failure == "timeout":
                raise TimeoutError
            state = read()
            p.ib.now += timedelta(seconds=11)
            return state

        def recheck(now):
            checks.append(m.market.recheck(now))
            return checks[-1]

        sample = replace(m, market=replace(m.market, recheck=recheck))
        with patch.object(guard, "read_state", delayed_read):
            return step(r, config, guard, sample, saved, version, candidate, facts, journal, **kwargs)

    with patch.object(roll, "_step", interrupt):
        assert _run(p, 0, diverging_close=True).reasons == (REVIEW,)
    assert samples == [(Decimal("9999.70"), Decimal("9979.90"))]
    assert checks == (["PILOT_QUOTE_TIME"] if failure == "slow" else [])
    assert (_saved(p), _cap(p)) == before
    _assert_held(p, 300)
    assert not grants
