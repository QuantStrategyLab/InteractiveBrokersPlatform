"""Scheduled recovery with synthetic Gateway connections and versioned objects."""

from dataclasses import replace
from decimal import Decimal
import logging
from unittest.mock import Mock, patch

import pytest
from quant_platform_kit.common import _account_run_lease as leases
from quant_platform_kit.common.execution_state import AccountSubmissionError
from quant_platform_kit.common.pilot_reservations import _parse

from interactive_brokers_platform.application import v2_pilot_run_lease as runs
from interactive_brokers_platform.application.v2_pilot_live_factory import verified_cycle
from interactive_brokers_platform.application.v2_pilot_trade_evidence import TradeEvidence
from interactive_brokers_platform.application.v2_pilot_wiring import connect_broker
from tests.test_v2_pilot_requote import _tick
from tests.test_v2_pilot_trend import _pilot, _run, prices as prices  # noqa: F401
from tests.test_v2_pilot_wiring import wire


PURPOSE = "run_pilot_rehearsal"
BLOCKED = ("PILOT_RUN_LEASE_UNAVAILABLE",)
AGE = 65 * 60


class Crash(BaseException):
    pass


def _connection(p, *, host="synthetic", port=4002, client_id=1):
    session = connect_broker(lambda *a, **kw: p.ib, host=host, port=port, client_id=client_id,
                             timeout=2, readonly=False)
    digest = replace(wire(), broker_session=session)._connection().connection_digest
    p.runtime = replace(p.runtime, connection_digest=digest)
    p.ib.isConnected = Mock(return_value=True)


def _setup(monkeypatch, prices, books=True, gap=3 * 3600):
    p = _pilot(monkeypatch, prices, automatic=books, gap=gap)
    _connection(p)
    monkeypatch.setattr(leases, "utc_now_iso", lambda: p.ib.now.isoformat())
    _tick(p, 60)
    return p


@pytest.fixture
def pilot(monkeypatch, prices):
    return _setup(monkeypatch, prices)


def _hold(p, purpose=PURPOSE):
    return runs._manager(p.runtime, purpose).acquire(purpose)


def _state(p):
    return _parse(runs.PilotStore(p.ns.capital_state).load()[0])


def _history(state):
    assert state.history is not None
    return state.history


def _snapshots(p):
    return [runs.PilotStore(uri).load() for uri in (p.ns.baseline_state, p.ns.capital_state, p.ns.signal_state)]


def _blocked(p):
    receipt = _run(p)
    assert receipt.status == "blocked" and receipt.reasons == BLOCKED
    assert not p.ib.writes


def test_crash_after_acquire_takes_over_once_before_work(pilot, monkeypatch, caplog):
    p = pilot
    monkeypatch.setenv("K_INSTANCE_ID", "worker-a")
    stale = _hold(p)
    record, _ = stale.manager._read()
    assert record["holder"]["instance"] == "worker-a:ibkr:" + p.runtime.connection_digest
    assert "synthetic" not in record["holder"]["instance"]
    monkeypatch.setenv("K_INSTANCE_ID", "worker-b")
    _tick(p, AGE)
    before = _snapshots(p)
    checks = []

    def connected():
        checks.append((stale.manager._read(), _snapshots(p)))
        return True

    p.ib.isConnected.side_effect = connected
    with caplog.at_level(logging.INFO, logger=runs.__name__):
        result = _run(p)
    assert [r.message for r in caplog.records if r.name == runs.__name__] == ["Pilot account run lease taken over"]
    assert checks[0] == ((record, stale.version), before)
    (new, _), after = checks[1]
    assert len(checks) == 2 and new["state"] == "held" and new["run_id"] != stale.run_id
    assert new["holder"]["instance"].startswith("worker-b:")
    assert after == [(text, generation + 1) for text, generation in before]
    assert result.status == "completed" and result.evidence and result.evidence.submitted, result.reasons
    released, _ = stale.manager._read()
    assert released["run_id"] == new["run_id"] and released["state"] == "released"


def test_crash_at_broker_preserves_attempt_and_reservation(pilot):
    p = pilot
    place = p.ib.placeOrder

    def crash(*args):
        place(*args)
        raise Crash

    with patch.object(p.ib, "placeOrder", crash), patch.object(leases.AccountRunLease, "release"):
        with pytest.raises(Crash):
            _run(p)
    manager = runs._manager(p.runtime, PURPOSE)
    old, _ = manager._read()
    attempts = manager.journal.read_state()["attempts"]
    pending = _state(p).pending
    assert old["state"] == "held" and len(attempts) == len(pending) == len(p.ib.writes) == 1
    assert attempts[pending[0].attempt_id]["certainty"] in ("PREPARED", "UNKNOWN")
    _tick(p, AGE)
    p.runtime = replace(p.runtime, _working={})
    result = _run(p)
    assert result.reasons != BLOCKED and manager._read()[0]["run_id"] != old["run_id"]
    assert manager.journal.read_state()["attempts"] == attempts
    assert _state(p).pending == pending and len(p.ib.writes) == 1


@pytest.mark.parametrize("fault", [
    "young", "future", "client", "host", "port", "service", "legacy", "register", "renew", "reauthorize",
])
def test_ineligible_holder_stays_held(pilot, fault):
    p = pilot
    original = p.runtime
    if fault == "legacy":
        p.runtime = replace(original, connection_digest="")
    manager = runs._manager(p.runtime, PURPOSE)
    if fault == "service":
        manager = replace(manager, holder=replace(manager.holder, service="another-service"))
    manager.acquire(fault if fault in ("register", "renew", "reauthorize") else PURPOSE)
    p.runtime = original
    if fault in ("client", "host", "port"):
        _connection(p, **{"client": dict(client_id=2), "host": dict(host="other"), "port": dict(port=7497)}[fault])
    _tick(p, {"young": AGE - 1, "future": -1}.get(fault, AGE))
    before = manager._read(), _snapshots(p)
    _blocked(p)
    assert before == (manager._read(), _snapshots(p))
    p.ib.isConnected.assert_not_called()


def test_no_books_keeps_original_stop(monkeypatch, prices):
    p = _setup(monkeypatch, prices, books=False)
    stale = _hold(p)
    _tick(p, AGE)
    _blocked(p)
    stale.manager.assert_held(stale)


@pytest.mark.parametrize("purpose", ["register", "renew", "reauthorize"])
def test_non_execution_call_cannot_take_over(pilot, purpose):
    p = pilot
    stale = _hold(p)
    _tick(p, AGE)
    result = runs.run_with_lease(p.runtime, p.ib.now.date(), purpose, Mock(), TradeEvidence.start(p.runtime))
    assert result.reasons == BLOCKED
    stale.manager.assert_held(stale)


@pytest.mark.parametrize("after", [False, True])
def test_connection_lost(pilot, after):
    p = pilot
    stale = _hold(p)
    _tick(p, AGE)
    before = _snapshots(p)
    p.ib.isConnected.side_effect = [True, False] if after else [False]
    _blocked(p)
    record, version = stale.manager._read()
    assert record["state"] == "held" and (version != stale.version) == after
    assert _snapshots(p) == [(text, generation + int(after)) for text, generation in before]


def test_cached_connection_state_is_not_proof(pilot, monkeypatch):
    p = pilot
    stale = _hold(p)
    _tick(p, AGE)
    monkeypatch.setattr(p.ib, "reqCurrentTime", Mock(side_effect=TimeoutError))
    _blocked(p)
    record, version = stale.manager._read()
    assert record["state"] == "held" and version != stale.version


@pytest.mark.parametrize("target", ["baseline_state", "capital_state", "signal_state"])
def test_missing_state_blocks_before_first_rewrite(pilot, target):
    p = pilot
    stale = _hold(p)
    _tick(p, AGE)
    blob = runs.PilotStore(getattr(p.ns, target))._blob()
    del blob._bucket.documents[blob._name]
    before = _snapshots(p)
    _blocked(p)
    record, version = stale.manager._read()
    assert record["state"] == "held" and version != stale.version
    assert _snapshots(p) == before


def test_normal_gap_review_still_applies(monkeypatch, prices):
    p = _setup(monkeypatch, prices, gap=1200)
    stale = _hold(p)
    _tick(p, AGE)
    assert _run(p).status == "blocked" and not p.ib.writes
    assert _state(p).last_gap_at and stale.manager._read()[0]["state"] == "released"


def _sample(p):
    old = _hold(p)
    cycle = verified_cycle(p.runtime, old)
    guard = cycle._guard(p.runtime.registration_sha256)
    record = guard.begin_sample(cycle.day)
    assert record is not None
    values = {tag: Decimal(row.value) for tag, row in p.ib.values.items()}
    return old, cycle.cap, lambda: record(values)


def test_old_sample_saved_before_takeover_is_fenced_intact(pilot):
    p = pilot
    old, cap, record = _sample(p)
    _tick(p, AGE)
    seen = []

    def connected():
        if not seen:
            old.manager.assert_held(old)
            record()
        seen.append(cap.load())
        return True

    p.ib.isConnected.side_effect = connected
    _run(p)
    before, after = seen
    assert _history(_parse(before[0]))["sample"]["values"]
    assert after == (before[0], before[1] + 1)


def test_old_callback_reads_new_generation_after_fence_but_cannot_pass_lease_check(pilot):
    # The pause in exec-report-2 is before record() loads capital, not before its CAS.
    p = pilot
    old, cap, record = _sample(p)
    prior = cap.load()
    _tick(p, AGE)
    resumed = []

    def connected():
        if p.ib.isConnected.call_count == 2:
            assert cap.load() == (prior[0], prior[1] + 1)
            with patch.object(cap, "compare_and_set") as write:
                with pytest.raises(AccountSubmissionError, match="not held"):
                    record()
                write.assert_not_called()
            resumed.append(old.manager._read()[0]["run_id"])
        return True

    p.ib.isConnected.side_effect = connected
    assert _run(p).status == "completed"
    assert len(resumed) == 1 and resumed[0] != old.run_id


@pytest.mark.parametrize("during", [False, True])
def test_old_write_already_past_lease_check(pilot, during):
    p = pilot
    old, cap, record = _sample(p)
    with patch.object(cap, "compare_and_set", side_effect=Crash) as paused, pytest.raises(Crash):
        record()
    _tick(p, AGE)
    writes = []

    def resume():
        with pytest.raises(AccountSubmissionError, match="not held"):
            old.manager.assert_held(old)
        writes.append(cas(cap, *paused.call_args.args))

    cas = runs.GcsPilotCapStateStore.compare_and_set

    def fence(store, text, generation):
        if during and store._object_name == cap._object_name and not writes:
            resume()
        return cas(store, text, generation)

    def connected():
        if not during and p.ib.isConnected.call_count == 2:
            resume()
        return True

    p.ib.isConnected.side_effect = connected
    with patch.object(runs.GcsPilotCapStateStore, "compare_and_set", fence):
        result = _run(p)
    assert writes == [during]
    successor, _ = old.manager._read()
    assert successor["run_id"] != old.run_id
    if during:
        assert result.reasons == BLOCKED and successor["state"] == "held" and not p.ib.writes
        assert _history(_state(p))["sample"]["values"]
        _tick(p, AGE)
        assert _run(p).reasons != BLOCKED
        final, _ = old.manager._read()
        assert final["state"] == "released" and final["run_id"] != successor["run_id"]
    else:
        assert result.status == "completed" and successor["state"] == "released"


def test_interrupted_sample_is_measured_again_and_breach_latches(pilot):
    p = pilot
    with patch.object(p.ib, "reqAccountUpdates", side_effect=Crash), patch.object(leases.AccountRunLease, "release"):
        with pytest.raises(Crash):
            _run(p)
    assert "values" not in _history(_state(p))["sample"]
    _tick(p, AGE)
    p.ib.values["NetLiquidation"].value = "1950"
    p.ib.values["UnrealizedPnL"].value = "-50"
    reads = p.ib.refreshes
    _run(p)
    state = _state(p)
    assert p.ib.refreshes > reads and state.daily_latched_at and state.max_loss_latched_at
    assert Decimal(_history(state)["breach"]["pnl"]) == -50
    p.ib.values["NetLiquidation"].value = "2000"
    p.ib.values["UnrealizedPnL"].value = "0"
    _tick(p, 60)
    _run(p)
    assert _state(p).max_loss_latched_at == state.max_loss_latched_at and not p.ib.writes


def test_late_journal_create_after_takeover_blocks_before_work(pilot):
    p = pilot
    create = p.objects.create_text
    delayed = []

    def pause(uri, data, content_type):
        if "/account_submissions/" in uri:
            delayed.append((uri, data, content_type))
            raise Crash
        return create(uri, data, content_type)

    with patch.object(p.objects, "create_text", pause), patch.object(leases.AccountRunLease, "release"):
        with pytest.raises(Crash):
            _run(p)
    manager = runs._manager(p.runtime, PURPOSE)
    old, _ = manager._read()
    assert len(delayed) == 1 and not manager.journal.read_state()["attempts"]
    _tick(p, AGE)

    def connected():
        if p.ib.isConnected.call_count == 2:
            assert manager._read()[0]["run_id"] != old["run_id"]
            assert create(*delayed.pop())
        return True

    p.ib.isConnected.side_effect = connected
    _blocked(p)
    assert not delayed and manager._read()[0]["state"] == "held"
    attempt, = manager.journal.read_state()["attempts"].values()
    assert attempt["certainty"] == "PREPARED"


def test_two_recoveries_racing_at_lease_write_execute_only_once(pilot):
    p = pilot
    stale = _hold(p)
    _tick(p, AGE)
    write = p.objects.write_text_if_version
    winners = []

    def compete(uri, data, version, mime):
        if uri == stale.manager.uri and version == stale.version:
            with patch.object(p.objects, "write_text_if_version", write):
                winners.append(_run(p))
        return write(uri, data, version, mime)

    with patch.object(p.objects, "write_text_if_version", compete):
        assert _run(p).reasons == BLOCKED
    winner, = winners
    assert winner.status == "completed" and winner.evidence.submitted == 1
    assert len(p.ib.writes) == 1 and stale.manager._read()[0]["state"] == "released"
