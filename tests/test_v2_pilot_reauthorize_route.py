"""Owner-only pilot re-authorization with synthetic Gateway and account storage."""

from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
import json
from unittest.mock import Mock

import pytest
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard, _parse
from quant_platform_kit.common.runtime_control_client import PilotControlRejected
from quant_platform_kit.risk.pilot_live_cap import _parse_state, parse_pilot_cap_record

from interactive_brokers_platform.application import v2_pilot_live_factory as factory
from interactive_brokers_platform.application.v2_pilot_run_lease import PilotStore, _manager
from interactive_brokers_platform.application.v2_pilot_wiring_config import PREFIX, REAUTHORIZATION
from interactive_brokers_platform.entrypoints import v2_pilot_reauthorize_route as route
from interactive_brokers_platform.entrypoints import v2_pilot_register_route as registration
from tests.test_v2_pilot_config import NOW
from tests.test_v2_pilot_execute_route import _settings
from tests.test_v2_pilot_observe_route import CLAIMS, HEADERS, check_call
from tests.test_v2_pilot_register_route import OPS_CLAIMS, _capture_and_pin, service as service
from tests.test_v2_pilot_renewal import CAP_NAME, pin_successor

PATH = "/v2-pilot-reauthorize"
FLAG = PREFIX + "REAUTHORIZE_ENABLED"
PIN = PREFIX + "REAUTHORIZATION_SHA256"
AFTER = NOW + timedelta(seconds=1)


@pytest.mark.parametrize("mode", ["paper", "live"])
@pytest.mark.parametrize("override", [
    {FLAG: None}, {FLAG: "false"}, {FLAG: "True"}, {FLAG: "true "},
    {"K_SERVICE": "other"}, {PREFIX + "SERVICE_NAME": "other"}, {},
])
def test_only_bound_service_with_exact_switch(strategy_module_factory, mode, override):
    main = strategy_module_factory(**(_settings(mode) | {FLAG: "true"} | override))
    assert (PATH in {rule.rule for rule in main.app.url_map.iter_rules()}) == (not override)


def _enable(monkeypatch, service):
    monkeypatch.setenv(FLAG, "true")
    route.register_reauthorize_route(service.main)
    monkeypatch.setattr(route, "connect_ib", service.connect)
    monkeypatch.setattr(route, "read_gcs_object", service.reader)
    monkeypatch.setattr(route, "_utc_now", lambda: AFTER)
    return lambda: service.client.post(PATH, headers=HEADERS, json={})


def test_auth_body_service_and_lock_before_io(monkeypatch, service):
    post = _enable(monkeypatch, service)
    client = service.client
    assert client.get(PATH).status_code == 405
    assert client.post(PATH, json={}).status_code == 403
    service.verifier.return_value = CLAIMS | {"sub": "other"}
    assert post().status_code == 403
    service.verifier.return_value = OPS_CLAIMS
    for body in ({"approval_id": "other"}, [], None):
        assert client.post(PATH, headers=HEADERS, json=body).status_code == 400
    assert client.post(PATH + "?mode=live", headers=HEADERS, json={}).status_code == 400
    with service.main.STRATEGY_RUN_LOCK:
        assert post().status_code == 409
    monkeypatch.setenv(FLAG, "false")
    assert post().status_code == 404
    monkeypatch.setenv(FLAG, "true")
    monkeypatch.setenv("K_SERVICE", "other")
    assert post().status_code == 404
    service.connect.assert_not_called()
    service.reader.assert_not_called()
    service.upload.assert_not_called()


@pytest.mark.parametrize("fault", ["account", "pin", "registration", "receipts", "client"])
def test_preflight_required(monkeypatch, service, fault):
    post = _enable(monkeypatch, service)
    if fault != "pin":
        monkeypatch.setenv(PIN, "b" * 64)
    if fault != "registration":
        monkeypatch.setenv(PREFIX + "REGISTRATION_SHA256", "a" * 64)
    if fault == "account":
        monkeypatch.setattr(service.main, "ACCOUNT_IDS", ["other"])
    if fault == "client":
        monkeypatch.setattr(service.main, "IB_CLIENT_ID", 0)
    if fault == "receipts":
        monkeypatch.delenv(PREFIX + "RECEIPTS")
    assert post().status_code == 503
    service.connect.assert_not_called()


@pytest.fixture
def locked(monkeypatch, service):
    post = _enable(monkeypatch, service)
    monkeypatch.setenv(FLAG, "false")
    _capture_and_pin(monkeypatch, service)
    assert service.post().json["status"] == "completed"
    service.blob.reset_mock()
    store = PilotStore(service.deployment.namespace.capital_state)
    raw, version = store.load()
    initial = _parse(raw)
    guard = replace(_parse_state(initial.guard), latched_at=NOW)
    before = replace(initial, guard=guard.dump(), daily_latched_at=NOW, daily_latched_on=NOW.date())
    assert store.compare_and_set(before._dump(), version)
    service.store, service.before = store, before
    service.archive = pin_successor(monkeypatch, service, signed=AFTER, approval_id="approval-b", max_daily_loss_usd="18")
    successor = parse_pilot_cap_record(service.docs[CAP_NAME].decode())
    proof = dict(schema_version=REAUTHORIZATION, approval_id="approval-b",
                 cap_record_digest=successor.digest, max_loss_reapproval="owner")
    service.docs[REAUTHORIZATION] = json.dumps(proof).encode()
    monkeypatch.setenv(PIN, sha256(service.docs[REAUTHORIZATION]).hexdigest())
    monkeypatch.setenv(PREFIX + "APPROVAL_ID", "approval-b")
    monkeypatch.setenv(FLAG, "true")
    service.pilot.ib.now = AFTER
    service.forbidden = Mock(side_effect=AssertionError("order operation"))
    monkeypatch.setattr(PilotReservationGuard, "reserve_order", service.forbidden)
    monkeypatch.setattr(service.pilot.ib, "placeOrder", service.forbidden)
    monkeypatch.setattr(service.pilot.ib, "cancelOrder", service.forbidden)

    def assemble(*args, **kwargs):
        service.runtime = registration.build_registration_runtime(*args, **kwargs)
        return service.runtime

    monkeypatch.setattr(route, "build_registration_runtime", assemble)
    yield post
    service.forbidden.assert_not_called()
    service.signals.assert_not_called()


@pytest.mark.parametrize("service", ["live", "paper"], indirect=True)
def test_recovery_changes_only_approved_terms_and_cumulative_lock(monkeypatch, service, locked):
    observed = service.pilot.ib.refreshes
    recover = PilotReservationGuard.recover

    def under_lease(guard, **kwargs):
        assert json.loads(service.pilot.objects[service.deployment.lease_state])["state"] == "held"
        guard.session.require_writer_authority()
        assert kwargs["facts"].loss.observed_at == AFTER
        return recover(guard, **kwargs)

    monkeypatch.setattr(PilotReservationGuard, "recover", under_lease)
    result = locked()
    assert result.status_code == 200 and result.json["status"] == "completed", result.json
    assert result.json["reasons"] == ["PILOT_DAILY_LOSS_LATCHED"]
    assert service.pilot.ib.refreshes > observed and service.connect.call_args.kwargs["readonly"] is True
    before = service.before
    cap = parse_pilot_cap_record(service.docs[CAP_NAME].decode())
    expected = replace(_parse_state(before.guard), digest=cap.digest, signed_at=AFTER, latched_at=None)
    after = _parse(service.store.load()[0])
    assert after == replace(before, approval_id="approval-b", guard=expected.dump(), max_daily_loss_usd=18)
    mode = service.deployment.mode
    receipt = json.loads(check_call(service.blob, result, "reauthorize", "completed", mode=mode,
                                    artifact=mode + "/receipts/", received=AFTER))
    e = receipt["evidence"]
    assert e["reserved"] == e["place_calls"] == e["cancel_calls"] == 0
    assert dict(e["decision"]["approval_pins"])[REAUTHORIZATION] == sha256(service.docs[REAUTHORIZATION]).hexdigest()
    _check_permit_required(monkeypatch, service.runtime, mode)
    assert locked().json["status"] == "blocked"
    assert _parse(service.store.load()[0]) == after


def _check_permit_required(monkeypatch, runtime, mode):
    assert not runtime.guard.paper_enabled and not runtime.guard.pilot_live_enabled
    enabled = replace(runtime.guard, paper_enabled=mode == "paper", pilot_live_enabled=mode == "live")
    # A subsequent normal execution has a write-capable connection but still needs a separate permit.
    identity = replace(runtime.read_identity(), live_write_access=mode == "live")
    permit = Mock(side_effect=PilotControlRejected())
    if mode == "live":
        monkeypatch.setattr(factory, "require_pilot_runtime_control", permit)
    else:
        runtime = replace(runtime, paper_permit=permit)
    with pytest.raises(PilotControlRejected):
        factory.build_pilot_cycle(replace(runtime, guard=enabled, read_identity=lambda: identity))
    permit.assert_called_once()


@pytest.mark.parametrize("fault", [
    "pin", "approval_id", "cap_record_digest", "max_loss_reapproval", "predecessor", "writer", "lease", "gateway",
])
def test_refusal_preserves_locks(monkeypatch, service, locked, fault):
    if fault == "pin":
        service.docs[REAUTHORIZATION] += b" "
    elif fault == "predecessor":
        del service.docs[service.archive]
    elif fault == "writer":
        monkeypatch.setenv(PREFIX + "WRITER_GENERATION", "other")
    elif fault == "lease":
        deployment = service.deployment
        runtime = replace(service.pilot.runtime, namespace=deployment.namespace, lease_state=deployment.lease_state)
        manager = _manager(runtime, "other")
        manager.acquire("other")
    elif fault == "gateway":
        service.pilot.ib.accounts = ["other"]
    else:
        proof = json.loads(service.docs[REAUTHORIZATION]) | {fault: "other"}
        service.docs[REAUTHORIZATION] = json.dumps(proof).encode()
        monkeypatch.setenv(PIN, sha256(service.docs[REAUTHORIZATION]).hexdigest())
    result = locked()
    assert result.json["status"] == "blocked" and result.json["reasons"]
    assert _parse(service.store.load()[0]) == service.before
