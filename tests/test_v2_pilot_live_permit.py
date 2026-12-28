"""LIVE authorization against synthetic versioned permits, console replies and broker calls."""

from dataclasses import replace
import json

import pytest
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common._pilot_observation_marker import not_submitted
from quant_platform_kit.common.execution_state import AccountSubmissionError
from quant_platform_kit.common.runtime_control_client import PilotControlRejected
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardedExecutionPort, SessionGuardRejected

from interactive_brokers_platform.application import v2_pilot_status as status
from interactive_brokers_platform.application.v2_pilot_children import CANCEL_REQUEST
from interactive_brokers_platform.application.v2_pilot_live_factory import _PilotCycle, build_pilot_cycle
from interactive_brokers_platform.application.v2_pilot_run_lease import PilotSession, _PilotSettlementStore
from interactive_brokers_platform.application.v2_pilot_wiring_config import PREFIX
from tests.pilot_live_support import Harness
from tests.test_v2_pilot_execute_route import LIVE, _settings
from tests.test_v2_pilot_flex import SECRETS
from tests.test_v2_pilot_requote import _closed, _requests, _start, _tick
from tests.test_v2_pilot_status import PERMIT, _text, _wiring
from tests.test_v2_pilot_wiring import B, live_env, reason


@pytest.mark.parametrize("uri", [None, "", "live-stop", B + "live/stop/", B + "live/../stop"])
def test_live_execution_route_requires_configured_object(strategy_module_factory, uri):
    main = strategy_module_factory(**(_settings("live") | {PREFIX + "STOP_OBJECT": uri}))
    assert LIVE not in {rule.rule for rule in main.app.url_map.iter_rules()}


def test_live_object_is_isolated_and_required(monkeypatch):
    for other in ("paper/stop", "live/marker/stop", "live/halt"):
        assert reason(live_env() | {PREFIX + "STOP_OBJECT": B + other}) == "namespace_overlap"
    p = Harness(monkeypatch)
    with pytest.raises(SessionGuardRejected):
        build_pilot_cycle(replace(p.runtime, live_permit=None))


def _document(revision=1, enabled=True):
    return json.dumps(dict(schema_version="pilot-live-permit.v1", enabled=enabled, stop_revision=revision))


def _install(monkeypatch, pilot):
    monkeypatch.setattr(status, "_STOPS", {})
    monkeypatch.setattr(status, "_SOURCES", {})
    gap = int(pilot.runtime.max_observation_gap.total_seconds())
    wiring = _wiring(pilot, STOP_OBJECT=PERMIT + ".live", MAX_OBSERVATION_GAP_SECONDS=str(gap))
    ports = wiring.status_inputs(pilot.runtime.now, SECRETS)
    pilot.runtime = replace(pilot.runtime, live_permit=ports["live_permit"])
    return GcsPilotCapStateStore(wiring.deployment.namespace.stop_object)


@pytest.mark.parametrize("text", [None, _text(), _document(0), _document(True), _document(enabled=1),
                                  _document().replace("{", '{"extra":1,'), _document().replace("{", '{"enabled":false,')])
def test_live_reader_refuses_missing_malformed_and_paper_permits(monkeypatch, text):
    pilot = Harness(monkeypatch)
    store = _install(monkeypatch, pilot)
    if text:
        assert store.compare_and_set(text, 0)
    with pytest.raises(PilotControlRejected):
        pilot.runtime.live_permit()
    with pytest.raises(PilotControlRejected):
        status._permit(_document())


def _pilot(monkeypatch, operation):
    if operation == "cancel":
        p = _start(monkeypatch)
        _tick(p, 301)
    else:
        p = Harness(monkeypatch, smoke_complete=True)
        p.initialize()
    store = _install(monkeypatch, p)
    assert store.compare_and_set(_document(), 0)
    return p, store


def _cancel_outcome(p):
    [result] = [json.loads(raw)["metadata"] for key, raw in p.objects.items()
                if key.endswith("/pilot_cancel_outcome.json")]
    return result


def _stop(monkeypatch, p, store, fault):
    if fault == "console_off":
        p.control.update(halted=True, stop_revision=2)
    elif fault == "console_disabled":
        p.control.update(trading_enabled=False)
    elif fault == "console_changed":
        p.control.update(revision=2)
    elif fault == "console_unreadable":
        p.timeout = True
    elif fault == "permit_unreadable":
        load = GcsPilotCapStateStore.load

        def unavailable(source):
            if source._object_name == store._object_name:
                raise TimeoutError()
            return load(source)

        monkeypatch.setattr(GcsPilotCapStateStore, "load", unavailable)
    elif fault == "halt":
        p.halt.update(halted=True, reason="OWNER_HALT")
    elif fault == "writer":
        original = PilotSession.require_writer_authority

        def refuse_once(session):
            monkeypatch.setattr(PilotSession, "require_writer_authority", original)
            raise AccountSubmissionError("writer unavailable")

        monkeypatch.setattr(PilotSession, "require_writer_authority", refuse_once)
    elif fault == "session":
        def closed(session):
            raise SessionGuardRejected("FUSE_SESSION_BLOCKED")

        monkeypatch.setattr(SessionGuardedExecutionPort, "require_open_now", closed)
    else:
        assert store.compare_and_set(_document(2, fault != "permit_off"), store.load()[1])


@pytest.mark.parametrize("operation", ["place", "cancel"])
def test_matching_permit_and_console_allow_one_call(monkeypatch, operation):
    p, store = _pilot(monkeypatch, operation)
    before = store.load()
    result = p.run()
    assert result.status == "completed"
    assert result.evidence.place_calls == int(operation == "place")
    assert result.evidence.cancel_calls == int(operation == "cancel")
    assert store.load() == before
    if operation == "cancel":
        assert _cancel_outcome(p) == {"outcome": "sent"}


@pytest.mark.parametrize("operation", ["place", "cancel"])
@pytest.mark.parametrize("fault", ["console_off", "console_unreadable", "permit_off", "permit_unreadable"])
def test_either_control_can_refuse_entry(monkeypatch, operation, fault):
    p, store = _pilot(monkeypatch, operation)
    _stop(monkeypatch, p, store, fault)
    with pytest.raises(PilotControlRejected):
        p.run()
    assert len(p.ib.writes) == int(operation == "cancel")
    assert not p.ib.cancels and not _requests(p)


def _after_write(monkeypatch, operation, stop):
    if operation == "cancel":
        create = _PilotSettlementStore._create

        def write(settlement, aid, suffix, data):
            created = create(settlement, aid, suffix, data)
            if suffix == CANCEL_REQUEST and created:
                stop()
            return created

        monkeypatch.setattr(_PilotSettlementStore, "_create", write)
    else:
        final = _PilotCycle._final

        def bind(cycle, order):
            final(cycle, order)
            stop()

        monkeypatch.setattr(_PilotCycle, "_final", bind)


@pytest.mark.parametrize("operation", ["place", "cancel"])
@pytest.mark.parametrize("fault", [
    "console_off", "console_disabled", "console_unreadable", "console_changed",
    "permit_off", "permit_unreadable", "permit_changed",
    "halt", "writer", "session",
])
def test_stop_after_last_write_prevents_broker_call(monkeypatch, operation, fault):
    p, store = _pilot(monkeypatch, operation)
    _after_write(monkeypatch, operation, lambda: _stop(monkeypatch, p, store, fault))
    receipt = p.run()
    expected = {
        "console_off": "PILOT_STOP_ACTIVE", "halt": "CENTRAL_HALT:OWNER_HALT",
        "writer": "PILOT_WRITER_AUTHORITY_UNAVAILABLE", "session": "FUSE_SESSION_BLOCKED",
    }.get(fault, "PILOT_CONTROL_UNAVAILABLE")
    assert receipt.status == "blocked" and receipt.reasons == (expected,), receipt.reasons
    assert receipt.evidence.place_calls == receipt.evidence.cancel_calls == 0
    assert not p.ib.cancels and len(p.ib.writes) == int(operation == "cancel")
    if fault == "halt":
        assert p.halt["halted"] is True
    if operation == "place":
        [attempt] = p.risk.session.read_state()["attempts"].values()
        assert not_submitted(attempt)
        assert any(key.endswith("/not_submitted.json") for key in p.objects)
        assert not p.risk.read_state().pending
    else:
        assert len(_requests(p)) == 1 and p.risk.read_state().pending
        assert receipt.evidence.decision.outcome == "NotSent"
        assert _cancel_outcome(p)["outcome"] == "not_sent"


def test_refused_cancel_cannot_authorize_requote_after_external_cancel(monkeypatch):
    p, store = _pilot(monkeypatch, "cancel")
    with monkeypatch.context() as patch:
        _after_write(patch, "cancel", lambda: _stop(patch, p, store, "permit_off"))
        assert p.run().status == "blocked"
    assert store.compare_and_set(_document(3), store.load()[1])
    assert p.run().status == "blocked" and not p.ib.cancels
    _closed(p)
    assert p.run().status == "completed"
    assert not p.risk.read_state().pending
    p.run()
    assert len(p.ib.writes) == 1 and not p.ib.cancels
