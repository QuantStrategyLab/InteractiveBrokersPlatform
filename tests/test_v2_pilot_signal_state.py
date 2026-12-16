"""Signal publication and recovery under the real pilot account lease."""

from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
import json
from unittest.mock import patch

import pytest
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common._execution_state_writer_identity import writer_handover_digest
from quant_platform_kit.common.execution_state import AccountSubmissionError
from quant_platform_kit.common.jsonio import canonical_json_bytes
from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError

from interactive_brokers_platform.application import v2_pilot_day_roll as roll
from interactive_brokers_platform.application import v2_pilot_signal_state as signals
from interactive_brokers_platform.application.v2_pilot_baseline import REVIEW
from interactive_brokers_platform.application.v2_pilot_registration import capture, register, release_stale_pilot_lease
from interactive_brokers_platform.application.v2_pilot_run_lease import _manager
from interactive_brokers_platform.application.v2_pilot_signals import PilotSignals
from interactive_brokers_platform.application.v2_pilot_wiring_config import REGISTRATION, PilotWiringError
from tests.pilot_live_support import Harness, initial_signal
from tests.test_v2_pilot_config import NOW, TABLE
from tests.test_v2_pilot_day_roll import DAY, NEXT, _next, _pilot, _saved
from tests.test_v2_pilot_registration import approve
from tests.test_v2_pilot_roll_recovery import _registered, _run
from tests.test_v2_pilot_run_lease import _approval, _lose_lease
from tests.test_v2_pilot_wiring import B, PEER, env, reason, wire
from tests.test_v2_pre_submit_guard import PreconditionFailed, _FakeGcsBlob


def _store(p):
    return GcsPilotCapStateStore(p.ns.signal_state)


def _load(p):
    return signals.load_signal(p.ns.signal_state, p.runtime.registration_sha256, p.tier)


def test_isolation_includes_both_accounts_legacy_and_derived_objects():
    for suffix in ("paper/capital.initialized", "live/signals", "live/baseline", "paper/marker/x", "paper/baseline"):
        assert reason(env(SIGNAL_STATE=B + suffix)) == "namespace_overlap"
    assert reason(env(SIGNAL_STATE=B + "paper/signal/")) == "malformed"
    assert reason(env(PEER_NAMESPACE_JSON=json.dumps(PEER | {"signal_state": B + "paper/signals"}))) == "namespace_overlap"
    assert reason(env(PEER_NAMESPACE_JSON=json.dumps(PEER | {"signal_state": "x"}))) == "malformed"
    assert reason({**env(SIGNAL_STATE=B + "old.scaling.json"),
                   "IBKR_V2_PAPER_STATE_GCS_URI": B + "old"}) == "legacy_namespace_overlap"


def test_registration_pins_initial_values_and_wires_a_fresh_reader(monkeypatch):
    p = Harness(monkeypatch, paper=True)
    initial = initial_signal(regime=False)
    raw = capture(p.runtime, initial)
    assert _store(p).load() == (None, 0)
    assert json.loads(raw)["initial_signal"] == initial.encode()
    digest = sha256(raw.encode()).hexdigest()
    p.docs[REGISTRATION] = raw
    p.runtime = replace(p.runtime, registration_sha256=digest)
    assert register(p.runtime).status == register(p.runtime).status == "completed"
    assert _load(p) == (initial, 1)
    assert _store(p).load() == (initial.dump(digest), 1)
    with pytest.raises(PilotWiringError):
        wire().signals(lambda: NOW)
    provider = wire(env(SIGNAL_STATE=p.ns.signal_state, REGISTRATION_SHA256=digest)).signals(lambda: NOW)
    read = provider.build_scaling_reader()
    assert read().state == initial.scaling.state
    assert _store(p).compare_and_set(initial.dump("a" * 64), 1)
    with pytest.raises(PilotLimitError):
        provider.build_scaling_reader()
    assert register(p.runtime).reasons == (REVIEW,)
    assert _store(p).load() == (initial.dump("a" * 64), 2)


@pytest.mark.parametrize("field", ["prior_regime_risk_on", "scaling", "hwm", "weights", "last_rebalance_signal_date"])
def test_reapproved_missing_field_never_defaults(monkeypatch, field):
    p = Harness(monkeypatch)
    data = json.loads(approve(p))
    del data["initial_signal"][field]
    body = canonical_json_bytes(data)
    p.docs[REGISTRATION] = body.decode()
    p.runtime = replace(p.runtime, registration_sha256=sha256(body).hexdigest())
    assert register(p.runtime).reasons == (REVIEW,)
    assert _store(p).load() == (None, 0)


@pytest.mark.parametrize("resume_same_day", [True, False])
def test_each_session_advances_once_even_after_interrupted_publication(monkeypatch, resume_same_day):
    p = _registered(monkeypatch)
    old, version = _load(p)
    assert version == 1
    save = roll.save

    def crash(uri, state, generation, guard):
        if state.staged is None:
            raise SystemExit
        return save(uri, state, generation, guard)

    with patch.object(roll, "save", crash), pytest.raises(SystemExit):
        _run(p, [999], ask=49.6)
    assert _saved(p)[0].staged
    first, version = _load(p)
    assert version == 2 and first.trade_date == NEXT and first.hwm.equity_usd == 998
    assert first.hwm.underwater_sessions == 1 and first.scaling.drawdown > 0
    if resume_same_day:
        before = _store(p).load()
        assert _run(p, [999], ask=50, seconds=30).status == "completed"
        saved, _ = _saved(p)
        assert saved.baseline.day_start_nav_usd == 999 and _store(p).load() == before
        provider = PilotSignals(p.ns.signal_state, saved.registration_sha256, p.tier, TABLE, lambda: p.runtime.now())
        p.runtime = replace(p.runtime, plan=provider.plan, build_scaling_reader=provider.build_scaling_reader)
        assert _run(p, [999], ask=50, seconds=60).status == "completed"
        assert _store(p).load() == before
    assert _run(p, [999, 998, 997], ask=49.2).status == "completed"
    state, version = _load(p)
    assert version == 4 and state.trade_date == DAY + timedelta(days=3)
    assert state.hwm.equity_usd == 996 and state.hwm.underwater_sessions == 3
    assert _saved(p)[0].baseline.day_start_nav_usd == 997
    assert state.scaling.drawdown > first.scaling.drawdown
    assert state.regime_risk_on == old.regime_risk_on and state.weights == old.weights
    assert not p.ib.writes


def test_cas_conflict_preserves_stage_and_retries_from_fresh_generation(monkeypatch):
    p = _pilot(monkeypatch)
    _next(p)
    store = _store(p)
    old, generation = store.load()
    save = signals.save_signal

    def conflict(uri, state, registration, version, guard):
        assert old and version == generation and store.compare_and_set(old, version)
        save(uri, state, registration, version, guard)

    with patch.object(signals, "save_signal", conflict):
        assert p.run().reasons == (REVIEW,)
    assert _saved(p)[0].staged and store.load() == (old, generation + 1)
    assert p.run().status == "completed"
    assert _load(p)[1] == generation + 2 and _load(p)[0].trade_date == NEXT
    assert not _saved(p)[0].staged and not p.ib.writes


@pytest.mark.parametrize("loss", ["writer", "lease"])
def test_authority_is_checked_at_signal_cas(monkeypatch, loss):
    p = _pilot(monkeypatch)
    _next(p)
    before = _load(p)
    save = signals.save_signal

    def revoke(*args):
        if loss == "lease":
            _lose_lease(p)
        else:
            key = next(k for k in p.objects if "/account_writer_ownership/" in k)
            raw, generation = p.objects.read_text_versioned(key)
            record = json.loads(raw)
            record["deployment"]["generation"] = "replacement"
            assert p.objects.write_text_if_version(key, json.dumps(record), generation, "application/json")
        save(*args)

    with patch.object(signals, "save_signal", revoke):
        if loss == "lease":
            with pytest.raises(AccountSubmissionError):
                p.run()
        else:
            assert p.run().reasons == (REVIEW,)
    assert _saved(p)[0].staged and _load(p) == before and not p.ib.writes


def test_stale_release_fences_a_still_pending_signal_write(monkeypatch):
    p = _registered(monkeypatch)
    store = _store(p)
    before, version = store.load()
    upload, pending = _FakeGcsBlob.upload_from_string, []

    def timeout(blob, text, **kwargs):
        if blob._name == store._object_name:
            pending.append((blob, text, kwargs))
            raise TimeoutError
        upload(blob, text, **kwargs)

    with patch.object(_FakeGcsBlob, "upload_from_string", timeout):
        assert _run(p, [999]).reasons == (REVIEW,)
    assert _saved(p)[0].staged and _run(p, [999]).reasons == ("PILOT_RUN_LEASE_UNAVAILABLE",)
    manager = _manager(p.runtime, "run_pilot_live")
    approval = _approval(manager)
    release_stale_pilot_lease(p.runtime, approval, writer_handover_digest(approval))
    assert store.load() == (before, version + 1)
    [(blob, text, kwargs)] = pending
    with pytest.raises(PreconditionFailed):
        upload(blob, text, **kwargs)
    assert _run(p, [999], ask=49.6, seconds=30).status == "completed"
    assert _load(p)[1] == version + 2 and _load(p)[0].hwm.underwater_sessions == 1
    assert _load(p)[0].hwm.equity_usd == 998
    assert not p.ib.writes


@pytest.mark.parametrize("fault", ["duplicate", "schema", "whitespace", "stale", "type", "tier"])
def test_bad_checkpoint_stops_before_a_plan(monkeypatch, fault):
    p = _pilot(monkeypatch)
    store = _store(p)
    text, version = store.load()
    assert text
    data = json.loads(text)
    if fault == "schema":
        data["schema_version"] = "other"
    if fault == "stale":
        data["trade_date"] = (DAY - timedelta(days=1)).isoformat()
    if fault == "type":
        data["regime_risk_on"] = 1
    if fault == "tier":
        data["risk_tier"] = "GROWTH_COMPOUNDING"
    body = canonical_json_bytes(data).decode()
    if fault == "whitespace":
        body += " "
    if fault == "duplicate":
        body = '{"weights":{},' + body[1:]
    assert store.compare_and_set(body, version)
    provider = wire(env(SIGNAL_STATE=p.ns.signal_state, REGISTRATION_SHA256="c" * 64)).signals(lambda: NOW)
    p.runtime = replace(p.runtime, plan=provider.plan, build_scaling_reader=provider.build_scaling_reader)
    assert p.run().reasons == ("PILOT_SIGNAL_STATE_UNAVAILABLE",)
    assert not p.ib.writes and not p.risk.read_state().pending
    assert store.load() == (body, version + 1)
