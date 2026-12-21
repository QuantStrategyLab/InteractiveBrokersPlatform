"""Account exclusion across scheduler deliveries, using synthetic versioned storage."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
import json
from unittest.mock import Mock, patch

import pytest
from google.api_core.exceptions import GatewayTimeout, ServiceUnavailable
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common._account_run_lease import AccountRunLease
from quant_platform_kit.common._execution_state_writer_identity import writer_handover_digest
from quant_platform_kit.common.execution_state import AccountSubmissionError
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardRejected

from interactive_brokers_platform.application.v2_pilot_baseline import REVIEW
from interactive_brokers_platform.application.v2_pilot_live_factory import _PilotCycle, build_pilot_cycle
from interactive_brokers_platform.application.v2_pilot_registration import release_stale_pilot_lease
from interactive_brokers_platform.application.v2_pilot_run_lease import PilotStore, _manager
from interactive_brokers_platform.entrypoints.v2_pilot_live import run_pilot_live
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests.pilot_live_support import Harness, TradingIB
from tests.pilot_outcome_support import _broker_book
from tests.test_v2_pilot_facts import DAY
from tests.test_v2_pilot_roll_recovery import _registered, _run, _saved
from tests.test_v2_pre_submit_guard import PreconditionFailed, _FakeGcsBlob


def _state(harness):
    return dict(harness.objects), dict(harness.objects.versions), harness.risk._store.load(), list(harness.ib.writes)


@pytest.mark.parametrize("paper", [False, True])
def test_overlapping_delivery_stops_before_identity_or_any_write(monkeypatch, paper):
    first = Harness(monkeypatch, paper=paper)
    first.initialize()
    entry = run_pilot_rehearsal if paper else run_pilot_live
    monkeypatch.setenv("K_REVISION", "revision-one")
    monkeypatch.setenv("K_INSTANCE_ID", "instance-one")
    key = first.runtime.lease_state
    identity = first.runtime.read_identity
    second = replace(first.runtime, read_identity=Mock(side_effect=AssertionError("contender observed broker")))
    held = []

    def observe():
        if not held:
            held.append(json.loads(first.objects[key]))
            before = _state(first)
            with ThreadPoolExecutor(max_workers=1) as executor:
                other = executor.submit(entry, signal_date=DAY, runtime=second).result(timeout=5)
            assert other.status == "blocked" and other.reasons == ("PILOT_RUN_LEASE_UNAVAILABLE",)
            assert other.evidence and other.evidence.count_states == {
                "planned": "unknown", "reserved": "measured_zero", "submitted": "measured_zero",
                "cancelled": "measured_zero", "rejected": "measured_zero", "unresolved": "unknown",
            }
            assert _state(first) == before
        return identity()

    receipt = entry(signal_date=DAY, runtime=replace(first.runtime, read_identity=observe))
    assert receipt.status == "completed" and len(first.ib.writes) == 1
    assert held[0]["state"] == "held" and held[0]["purpose"] == entry.__name__
    assert held[0]["holder"] == {
        "service": first.runtime.guard.service_name, "revision": "revision-one", "instance": "instance-one",
    }
    released = json.loads(first.objects[key])
    assert released["state"] == "released" and held[0]["run_id"] == released["run_id"]
    assert first.objects.versions[key] == 2


@pytest.mark.parametrize("fault", ["generation", "namespace", "service", "missing", "uri"])
def test_foreign_or_missing_writer_cannot_even_write_lease(monkeypatch, fault):
    live = Harness(monkeypatch)
    live.initialize()
    if fault == "missing":
        del live.objects[next(key for key in live.objects if "/account_writer_ownership/" in key)]
    elif fault == "uri":
        live.runtime = replace(live.runtime, lease_state=live.runtime.lease_state + ".other")
    else:
        field = {"service": "service_name", "namespace": "account_namespace", "generation": "generation"}[fault]
        identity = replace(live.runtime.writer_identity, **{field: "other"})
        live.runtime = replace(live.runtime, writer_identity=identity)
    before = _state(live)
    receipt = live.run()
    assert receipt.status == "blocked" and receipt.reasons == ("PILOT_WRITER_AUTHORITY_UNAVAILABLE",)
    assert _state(live) == before and live.reads == 0


def test_unreadable_lease_never_gets_replaced(monkeypatch):
    live = Harness(monkeypatch)
    live.initialize()
    live.objects.create_text(live.runtime.lease_state, "broken", "application/json")
    before = _state(live)
    assert live.run().reasons == ("PILOT_RUN_LEASE_UNAVAILABLE",)
    assert _state(live) == before


def _lose_lease(live):
    key = live.runtime.lease_state
    text, version = live.objects.read_text_versioned(key)
    held = json.loads(text)
    held["run_id"] = "b" * 32
    assert live.objects.write_text_if_version(key, json.dumps(held), version, "application/json")


def _on_final_heartbeat(pilot, action):
    def heartbeat():
        if reader.call_count == 2:
            action()
        return pilot.heartbeats

    reader = Mock(side_effect=heartbeat)
    pilot.runtime = replace(pilot.runtime, read_heartbeats=reader)


@pytest.mark.parametrize("stage", ["qualification", "final_heartbeat"])
def test_lost_lease_prevents_submission_and_cannot_release_successor(monkeypatch, stage):
    live = Harness(monkeypatch)
    live.initialize()
    if stage == "qualification":
        live.ib.on_qualify = lambda: _lose_lease(live)
    else:
        _on_final_heartbeat(live, lambda: _lose_lease(live))
    with pytest.raises(AccountSubmissionError, match="account run lease not held"):
        live.run()
    assert not live.ib.writes
    key = live.runtime.lease_state
    record = json.loads(live.objects[key])
    assert record["state"] == "held" and record["run_id"] == "b" * 32
    assert live.objects.versions[key] == 2
    if stage == "final_heartbeat":
        assert live.risk.read_state().pending
    else:
        assert not live.risk.session.read_state()["attempts"]


@pytest.mark.parametrize("paper", [False, True])
@pytest.mark.parametrize("stage", ["qualification", "final_heartbeat"])
def test_stop_before_final_permit_prevents_submission(monkeypatch, paper, stage):
    pilot = Harness(monkeypatch, paper=paper)
    pilot.initialize()

    def stop():
        pilot.control.update(stop_revision=2, halted=True)
        pilot.ib.now += timedelta(seconds=1.5)

    if stage == "qualification":
        pilot.ib.on_qualify = stop
    else:
        _on_final_heartbeat(pilot, stop)
    entry = run_pilot_rehearsal if paper else run_pilot_live
    receipt = entry(signal_date=DAY, runtime=pilot.runtime)
    reason = "PILOT_CONTROL_UNAVAILABLE" if paper else "PILOT_STOP_ACTIVE"
    assert receipt.status == "blocked" and receipt.reasons == (reason,)
    assert not pilot.ib.writes


@pytest.mark.parametrize("paper", [False, True])
@pytest.mark.parametrize("read", ["lease", "writer"])
def test_slow_final_authority_read_expires_quotes_before_placement(monkeypatch, paper, read):
    pilot = Harness(monkeypatch, paper=paper)
    pilot.initialize()
    entry = run_pilot_rehearsal if paper else run_pilot_live
    key = pilot.runtime.lease_state if read == "lease" else next(
        uri for uri in pilot.objects if "/account_writer_ownership/" in uri
    )
    versioned = pilot.objects.read_text_versioned

    def slow_read(uri):
        if uri == key:
            pilot.ib.now += timedelta(seconds=11)
            monkeypatch.setattr(pilot.objects, "read_text_versioned", versioned)
        return versioned(uri)

    _on_final_heartbeat(pilot, lambda: monkeypatch.setattr(pilot.objects, "read_text_versioned", slow_read))
    receipt = entry(signal_date=DAY, runtime=pilot.runtime)
    assert pilot.ib.now - pilot.quote.event_time > timedelta(seconds=10)
    assert receipt.status == "blocked" and receipt.reasons == ("PILOT_QUOTE_TIME",)
    assert not pilot.ib.writes


@pytest.mark.parametrize("paper", [False, True])
def test_final_permit_age_checked_after_read(monkeypatch, paper):
    pilot = Harness(monkeypatch, paper=paper)
    pilot.initialize()
    control = _PilotCycle.control

    def delayed(cycle):
        permit = control(cycle)
        if cycle.batch is not None:
            pilot.ib.now += timedelta(seconds=6)
        return permit

    monkeypatch.setattr(_PilotCycle, "control", delayed)
    entry = run_pilot_rehearsal if paper else run_pilot_live
    receipt = entry(signal_date=DAY, runtime=pilot.runtime)
    assert receipt.status == "blocked" and receipt.reasons == ("PILOT_CONTROL_UNAVAILABLE",)
    assert not pilot.ib.writes


def test_exception_releases_before_propagation(monkeypatch):
    live = Harness(monkeypatch)
    live.initialize()
    read = Mock(side_effect=RuntimeError("startup"))
    with pytest.raises(RuntimeError, match="startup"):
        run_pilot_live(signal_date=DAY, runtime=replace(live.runtime, read_identity=read))
    assert json.loads(live.objects[live.runtime.lease_state])["state"] == "released"
    assert live.run().status == "completed"


def _approval(manager, **changes):
    record, version = manager._read()
    return json.dumps({
        "schema_version": "account-lease-release.v1", "account": manager.journal.account_root,
        "stale_run_id": record["run_id"], "stale_holder": record["holder"], "lease_version": version,
        "reconciled_head_sha256": manager.journal.read_state()["head_sha256"],
        "released_by_owner_at": "2026-12-15T12:00:00Z", "old_revision_deleted": True, **changes,
    })


def _held(monkeypatch):
    live = Harness(monkeypatch)
    live.initialize()
    manager = _manager(live.runtime, "run_pilot_live")
    manager.acquire("run_pilot_live")
    return live, manager, manager._read()


def test_fence_rejects_outstanding_publication_under_successor(monkeypatch):
    monkeypatch.setenv("K_REVISION", "old")
    monkeypatch.setenv("K_INSTANCE_ID", "first")
    p = _registered(monkeypatch)
    baseline = GcsPilotCapStateStore(p.ns.baseline_state)
    cap = GcsPilotCapStateStore(p.ns.capital_state)
    upload, pending = _FakeGcsBlob.upload_from_string, []

    def timeout(blob, document, **kwargs):
        if blob._name == baseline._object_name and kwargs["if_generation_match"] == 2:
            pending.append((blob, document, kwargs))
            raise TimeoutError
        upload(blob, document, **kwargs)

    with patch.object(_FakeGcsBlob, "upload_from_string", timeout):
        assert _run(p, [1000]).reasons == (REVIEW,)
    assert _run(p, [1000], seconds=20).reasons == ("PILOT_RUN_LEASE_UNAVAILABLE",)
    monkeypatch.setenv("K_REVISION", "new")
    monkeypatch.setenv("K_INSTANCE_ID", "second")
    manager = _manager(p.runtime, "run_pilot_live")
    old, _ = manager._read()
    approval = _approval(manager)
    staged, generation = baseline.load()
    risk, version = cap.load()
    assert generation == 2 and _saved(p)[0].staged
    release_stale_pilot_lease(p.runtime, approval, writer_handover_digest(approval))
    assert manager._read()[0]["state"] == "released"
    assert baseline.load() == (staged, 3) and cap.load() == (risk, version + 1)

    def publish(blob, document, **kwargs):
        if blob._name == baseline._object_name:
            current, _ = manager._read()
            assert current["state"] == "held" and current["run_id"] != old["run_id"]
            assert kwargs["if_generation_match"] == 3
            stale_blob, data, request = pending.pop()
            assert data == document
            with pytest.raises(PreconditionFailed):  # GCS 412 on A's original request.
                upload(stale_blob, data, **request)
            assert baseline.load() == (staged, 3)
        upload(blob, document, **kwargs)

    with patch.object(_FakeGcsBlob, "upload_from_string", publish):
        assert _run(p, [1000], seconds=90).status == "completed"
    assert not pending and _saved(p)[1] == 4 and _saved(p)[0].staged is None
    assert manager._read()[0]["state"] == "released" and not p.ib.writes


@pytest.mark.parametrize("changes", [
    {}, {"schema_version": "other"}, {"account": "other"}, {"stale_run_id": "invalid"},
    {"stale_holder": {}}, {"lease_version": "other"}, {"reconciled_head_sha256": "f" * 64},
    {"old_revision_deleted": False}, {"released_by_owner_at": "invalid"}, {"extra": True},
])
def test_invalid_stale_approval_cannot_fence(monkeypatch, changes):
    live, manager, held = _held(monkeypatch)
    approval = _approval(manager, **changes)
    pin = writer_handover_digest(approval) if changes else "0" * 64
    with patch.object(GcsPilotCapStateStore, "compare_and_set") as cas:
        with pytest.raises(AccountSubmissionError, match=REVIEW):
            release_stale_pilot_lease(live.runtime, approval, pin)
        cas.assert_not_called()
    assert manager._read() == held


@pytest.mark.parametrize("target", ["baseline_state", "capital_state", "signal_state"])
@pytest.mark.parametrize("fault", ["conflict", "timeout", "missing", "readback"])
def test_stale_fence_failure_keeps_lease_without_retry(monkeypatch, target, fault):
    live, manager, held = _held(monkeypatch)
    approval = _approval(manager)
    name = GcsPilotCapStateStore(getattr(live.ns, target))._object_name
    reader = GcsPilotCapStateStore if target == "capital_state" else PilotStore
    cas, load = GcsPilotCapStateStore.compare_and_set, reader.load
    writes = []

    def fence(store, text, generation):
        writes.append(store._object_name)
        if fault == "timeout" and store._object_name == name:
            raise TimeoutError
        if fault == "conflict" and store._object_name == name:
            assert cas(store, text, generation)  # Another CAS wins even with identical bytes.
        return cas(store, text, generation)

    def read(store):
        if store._object_name == name:
            if fault == "missing":
                return None, 0
            if fault == "readback" and len(writes) == 3:
                return "changed", load(store)[1]
        return load(store)

    monkeypatch.setattr(GcsPilotCapStateStore, "compare_and_set", fence)
    monkeypatch.setattr(reader, "load", read)
    with pytest.raises(AccountSubmissionError, match=REVIEW):
        release_stale_pilot_lease(live.runtime, approval, writer_handover_digest(approval))
    assert manager._read() == held and not live.ib.writes
    order = [GcsPilotCapStateStore(uri)._object_name for uri in (live.ns.baseline_state, live.ns.capital_state, live.ns.signal_state)]
    count = {"missing": 0, "readback": 3}.get(fault, order.index(name) + 1)
    assert writes == order[:count]


def test_journal_change_after_fences_blocks_qpk_release(monkeypatch):
    live, manager, held = _held(monkeypatch)
    approval = _approval(manager)
    heads = [manager._journal_head(), "f" * 64]
    monkeypatch.setattr(AccountRunLease, "_journal_head", Mock(side_effect=heads))
    with patch.object(AccountRunLease, "release_stale") as release:
        with pytest.raises(AccountSubmissionError, match=REVIEW):
            release_stale_pilot_lease(live.runtime, approval, writer_handover_digest(approval))
        release.assert_not_called()
    assert manager._read() == held


def test_stale_release_recheck_preserves_original_error_when_cleanup_fails(monkeypatch):
    monkeypatch.setenv("K_REVISION", "old")
    monkeypatch.setenv("K_INSTANCE_ID", "old-instance")
    live, manager, _ = _held(monkeypatch)
    approval = _approval(manager)
    monkeypatch.setenv("K_REVISION", "new")
    monkeypatch.setenv("K_INSTANCE_ID", "new-instance")
    release_stale_pilot_lease(live.runtime, approval, writer_handover_digest(approval))

    original = GatewayTimeout("first journal read failed")
    listing = live.objects.list
    states = []

    def list_journal(prefix):
        states.append(json.loads(live.objects[live.runtime.lease_state])["state"])
        if len(states) == 2:
            raise original
        if len(states) == 3:
            raise ServiceUnavailable("cleanup journal read failed")
        return listing(prefix)

    monkeypatch.setattr(live.objects, "list", list_journal)
    with pytest.raises(GatewayTimeout) as error:
        live.run()
    assert error.value is original
    assert error.value.__notes__ == ["PILOT_RUN_LEASE_UNCONFIRMED"]
    assert states == ["released", "held", "held"]
    assert json.loads(live.objects[live.runtime.lease_state])["state"] == "held"
    assert not live.ib.writes


def test_release_conflict_after_submission_raises_without_retry(monkeypatch):
    live = Harness(monkeypatch)
    live.initialize()
    conflict = Mock(return_value=False)
    monkeypatch.setattr(live.objects, "write_text_if_version", conflict)
    with pytest.raises(AccountSubmissionError, match="account run lease write conflict"):
        live.run()
    assert len(live.ib.writes) == 1
    assert live.run().reasons == ("PILOT_RUN_LEASE_UNAVAILABLE",)
    assert len(live.ib.writes) == 1 and conflict.call_count == 1


def test_new_lease_can_record_partial_without_reviving_old_session(monkeypatch):
    live = Harness(monkeypatch, smoke_complete=True)
    live.initialize()
    assert live.run().status == "completed"
    [owner] = live.runtime._working.values()
    with pytest.raises(AccountSubmissionError):
        owner.session.require_writer_authority()
    _broker_book(live, 1)
    assert live.run().status == "completed"
    with pytest.raises(AccountSubmissionError):
        owner.session.require_writer_authority()
    assert live.risk.session.read_state()["attempts"][owner.grant.attempt_id]["filled_quantity"] == 1
    assert len(live.ib.writes) == 1


def test_inspection_cycle_cannot_execute_unleased_or_swap_adapters(monkeypatch):
    live = Harness(monkeypatch)
    live.initialize()
    before = _state(live)
    assert build_pilot_cycle(live.runtime).execute(DAY).reasons == ("PILOT_RUN_LEASE_REQUIRED",)
    other = TradingIB(live.ns.account_id)
    with pytest.raises(SessionGuardRejected, match="PILOT_IDENTITY_MISMATCH"):
        build_pilot_cycle(replace(live.runtime, ib=other))
    assert _state(live) == before and not other.writes


def test_writer_changed_during_snapshot_cannot_persist_observation(monkeypatch):
    live = Harness(monkeypatch)
    live.initialize()
    key = next(key for key in live.objects if "/account_writer_ownership/" in key)
    read = live.runtime.read_flex
    before = live.risk._store.load()

    def change_writer():
        text, version = live.objects.read_text_versioned(key)
        writer = json.loads(text)
        writer["deployment"]["generation"] = "other"
        assert live.objects.write_text_if_version(key, json.dumps(writer), version, "application/json")
        return read()

    live.runtime = replace(live.runtime, read_flex=change_writer)
    assert live.run().status == "blocked"
    assert live.risk._store.load() == before
    assert not live.ib.writes and not live.risk.session.read_state()["attempts"]


@pytest.mark.parametrize("stage", ["final_control", "broker_call"])
def test_lease_loss_after_final_authority_check_preserves_reservation(monkeypatch, stage):
    live = Harness(monkeypatch)
    live.initialize()
    place = live.ib.placeOrder
    snapshot = []

    def lose_authority():
        _lose_lease(live)
        snapshot.append(_state(live)[:3])

    def lose_after_submission(contract, order):
        trade = place(contract, order)
        lose_authority()
        return trade

    if stage == "final_control":
        live.on_control = lambda: lose_authority() if live.reads == 2 else None
    else:
        live.ib.placeOrder = lose_after_submission
    with pytest.raises(AccountSubmissionError, match="account run lease not held"):
        live.run()
    assert snapshot == [_state(live)[:3]]
    assert len(live.ib.writes) == 1 and live.risk.read_state().pending
