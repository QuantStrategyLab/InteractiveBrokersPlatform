"""First-day admission with real QPK state and synthetic broker and storage."""

from dataclasses import replace
from hashlib import sha256
import json
from unittest.mock import Mock

import pytest
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardRejected

from interactive_brokers_platform.application.v2_pilot_baseline import REVIEW, BaselineState, initialized, load
from interactive_brokers_platform.application.v2_pilot_registration import capture, register
from interactive_brokers_platform.application.v2_pilot_run_lease import _manager
from interactive_brokers_platform.application.v2_pilot_wiring_config import REGISTRATION
from tests.pilot_live_support import Harness, initial_signal
from tests.test_v2_pilot_facts import fill, report, trade
from tests.test_v2_pilot_wiring import B, env, reason, wire


def approve(pilot):
    text = capture(pilot.runtime, initial_signal())
    pilot.docs[REGISTRATION] = text
    pilot.runtime = replace(pilot.runtime, registration_sha256=sha256(text.encode()).hexdigest())
    return text


def _cap(pilot):
    return GcsPilotCapStateStore(pilot.ns.capital_state).load()


def test_namespace_pin_and_gap():
    for key in ("paper/capital", "paper/capital.initialized", "paper/marker/x", "paper/fuse", "live/baseline"):
        assert reason(env(BASELINE_STATE=B + key)) == "namespace_overlap"
    for malformed in ("0", "-1", "true", "1.5"):
        assert reason(env(MAX_OBSERVATION_GAP_SECONDS=malformed)) == "malformed"
    assert reason(env(ACCOUNT_TYPE="margin")) == "malformed"
    assert reason(env(REGISTRATION_SHA256="bad")) == "malformed"
    assert reason(env(BASELINE_STATE=B + "paper/baseline/")) == "malformed"
    text = b"synthetic"
    reader = wire(env(REGISTRATION_SHA256=sha256(text).hexdigest()), objects={REGISTRATION: text})
    assert reader.deployment.max_observation_gap.total_seconds() == 120
    assert reader.read_document(REGISTRATION) == text.decode()
    with pytest.raises(ValueError):
        wire(objects={REGISTRATION: text}).read_document(REGISTRATION)


@pytest.mark.parametrize("paper", [True, False])
def test_capture_is_read_only_and_register_is_exact_and_idempotent(monkeypatch, paper):
    pilot = Harness(monkeypatch, paper=paper)
    before = dict(pilot.objects)
    pilot.ib.values["NetLiquidation"].value = "999.99"
    raw = approve(pilot)
    assert before == pilot.objects and _cap(pilot) == (None, 0)
    assert load(pilot.ns.baseline_state) == (None, 0)
    data = json.loads(raw)
    assert data["account_type"] == "cash" and data["schema_version"] == REGISTRATION
    assert data["day_start_nav_usd"] == "1000" and data["measured_nav_usd"] == "999.99"
    pilot.ib.values["NetLiquidation"].value = "1000"
    assert register(pilot.runtime).status == "completed"
    saved, version = load(pilot.ns.baseline_state)
    assert saved and saved.baseline.day_start_nav_usd == 1000 and version == 1
    assert saved.registration_sha256 == pilot.runtime.registration_sha256
    assert initialized(pilot.ns.capital_state)
    text, _ = _cap(pilot)
    assert text and json.loads(json.loads(text)["body"])["day_start_nav_usd"] == "1000"
    cap = _cap(pilot)
    assert register(pilot.runtime).status == "completed"
    assert _cap(pilot) == cap and load(pilot.ns.baseline_state) == (saved, version)
    assert not pilot.ib.writes


@pytest.mark.parametrize("fault", ["fill", "order", "attempt", "nav", "cash", "unapproved", "unpinned", "margin"])
def test_register_remeasures_and_refuses_without_creating_history(monkeypatch, fault):
    pilot = Harness(monkeypatch, paper=True)
    approve(pilot)
    if fault == "fill":
        pilot.ib.executions = [fill()]
    if fault == "order":
        pilot.ib.active = [trade("BUY")]
    if fault == "attempt":
        _manager(pilot.runtime, "test").journal.reserve(pilot.order)
    if fault == "nav":
        pilot.ib.values["NetLiquidation"].value = "1000.02"
    if fault == "cash":
        pilot.ib.values["TotalCashValue"].value = "999"
    if fault == "unapproved":
        pilot.docs[REGISTRATION] += " "
    if fault == "unpinned":
        pilot.runtime = replace(pilot.runtime, registration_sha256=None)
    if fault == "margin":
        pilot.runtime = replace(pilot.runtime, read_flex=lambda: report(capabilities="PORTFOLIO MARGIN"))
    assert register(pilot.runtime).reasons == (REVIEW,)
    assert load(pilot.ns.baseline_state) == _cap(pilot) == (None, 0)
    assert not initialized(pilot.ns.capital_state) and not pilot.ib.writes


def test_crash_after_baseline_only_exact_approval_can_resume(monkeypatch):
    pilot = Harness(monkeypatch)
    text = approve(pilot)
    with monkeypatch.context() as patch:
        patch.setattr(PilotReservationGuard, "initialize", Mock(side_effect=TimeoutError))
        assert register(pilot.runtime).reasons == (REVIEW,)
    saved = load(pilot.ns.baseline_state)
    assert saved[1] == 1 and _cap(pilot) == (None, 0)
    with pytest.raises(ValueError):
        capture(pilot.runtime, initial_signal())
    other = text.replace('"measured_nav_usd":"1000"', '"measured_nav_usd":"999.99"')
    pilot.docs[REGISTRATION] = other
    assert register(replace(pilot.runtime, registration_sha256=sha256(other.encode()).hexdigest())).reasons == (REVIEW,)
    pilot.docs[REGISTRATION] = text
    assert register(pilot.runtime).status == "completed"
    assert saved == load(pilot.ns.baseline_state) and _cap(pilot)[1] == 1


def test_marker_before_cap_never_reinitializes(monkeypatch):
    pilot = Harness(monkeypatch)
    approve(pilot)
    with monkeypatch.context() as patch:
        patch.setattr(PilotReservationGuard, "_save", Mock(side_effect=SystemExit))
        with pytest.raises(SystemExit):
            register(pilot.runtime)
    assert initialized(pilot.ns.capital_state) and _cap(pilot) == (None, 0)
    monkeypatch.setattr(PilotReservationGuard, "initialize", fail := Mock())
    assert register(pilot.runtime).reasons == (REVIEW,)
    assert pilot.run().reasons == (REVIEW,)
    fail.assert_not_called()
    assert not pilot.ib.writes


def test_orphan_cap_blocks_before_new_measurement(monkeypatch):
    pilot = Harness(monkeypatch)
    approve(pilot)
    assert GcsPilotCapStateStore(pilot.ns.capital_state).compare_and_set("{}", 0)
    read = Mock()
    monkeypatch.setattr(pilot.ib, "reqPositions", read)
    assert register(pilot.runtime).reasons == (REVIEW,)
    with pytest.raises(ValueError):
        capture(pilot.runtime, initial_signal())
    read.assert_not_called()
    assert load(pilot.ns.baseline_state) == (None, 0)


def test_strict_frozen_baseline(monkeypatch):
    pilot = Harness(monkeypatch)
    pilot.initialize()
    saved, _ = load(pilot.ns.baseline_state)
    assert saved
    with pytest.raises(TypeError):
        getattr(saved.baseline, "positions")["QLD"] = 2
    raw = saved.dump()
    for mutation in (raw.replace('{"baseline":', '{"baseline":null,"baseline":'),
                     raw.replace('"cash_usd":"1000"', '"cash_usd":"NaN"'),
                     raw.replace('"positions":{}', '"positions":{"QLD":true}')):
        with pytest.raises(ValueError):
            BaselineState.parse(mutation)


def _incomplete(monkeypatch):
    pilot = Harness(monkeypatch)
    approve(pilot)
    initialize = PilotReservationGuard.initialize

    def dispute(guard, *, approval_id, facts):
        disputed = replace(facts, loss=replace(facts.loss, reconciled=False))
        return initialize(guard, approval_id=approval_id, facts=disputed)

    with monkeypatch.context() as patch:
        patch.setattr(PilotReservationGuard, "initialize", dispute)
        assert register(pilot.runtime).reasons == (REVIEW,)
    raw = _cap(pilot)[0]
    assert raw and json.loads(json.loads(raw)["body"])["init_incomplete"]
    assert pilot.run().reasons == (REVIEW,)
    return pilot


def test_existing_qpk_incomplete_initialization_resumes_with_fresh_evidence(monkeypatch):
    pilot = _incomplete(monkeypatch)
    assert register(pilot.runtime).status == "completed"
    raw = _cap(pilot)[0]
    assert raw and "init_incomplete" not in json.loads(json.loads(raw)["body"])
    assert not pilot.ib.writes


def test_changed_gap_cannot_override_registered_value(monkeypatch):
    from datetime import timedelta

    pilot = Harness(monkeypatch)
    approve(pilot)
    assert register(pilot.runtime).status == "completed"
    pilot.runtime = replace(pilot.runtime, max_observation_gap=timedelta(days=1))
    before = _cap(pilot)
    assert register(pilot.runtime).reasons == pilot.run().reasons == (REVIEW,)
    assert _cap(pilot) == before and not pilot.ib.writes


def test_read_only_live_connection_can_capture_and_confirm_but_cannot_execute(monkeypatch):
    pilot = Harness(monkeypatch)
    pilot.identity = replace(pilot.identity, live_write_access=False)
    approve(pilot)
    assert _cap(pilot) == (None, 0)
    assert register(pilot.runtime).status == "completed"
    assert initialized(pilot.ns.capital_state)
    with pytest.raises(SessionGuardRejected, match="PILOT_IDENTITY_MISMATCH"):
        pilot.run()
    assert not pilot.ib.writes and not pilot.ib.cancels


def test_writer_change_during_measurement_blocks_baseline_create(monkeypatch):
    pilot = Harness(monkeypatch)
    approve(pilot)
    key = next(uri for uri in pilot.objects if "/account_writer_ownership/" in uri)
    read = pilot.runtime.read_flex

    def handover():
        text, version = pilot.objects.read_text_versioned(key)
        owner = json.loads(text)
        owner["deployment"]["generation"] = "replacement"
        assert pilot.objects.write_text_if_version(key, json.dumps(owner), version, "application/json")
        return read()

    assert register(replace(pilot.runtime, read_flex=handover)).reasons == (REVIEW,)
    assert load(pilot.ns.baseline_state) == _cap(pilot) == (None, 0)
    assert not initialized(pilot.ns.capital_state)
