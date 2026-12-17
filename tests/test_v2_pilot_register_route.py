"""Offline first-session Scheduler calls with real approvals, leases and state."""

from dataclasses import replace
from hashlib import sha256
from importlib.metadata import version
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import ib_insync
import pandas_market_calendars
import pytest
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common._execution_state_writer_identity import initialize_writer_ownership
from quant_platform_kit.common.execution_state import AccountSubmissionSession, ExecutionMarkerStore

from interactive_brokers_platform.application import v2_pilot_route_auth as auth
from interactive_brokers_platform.application import v2_pilot_signal_inputs as inputs
from interactive_brokers_platform.application import v2_pilot_status as status
from interactive_brokers_platform.application.v2_pilot_baseline import REVIEW, load
from interactive_brokers_platform.application.v2_pilot_signal_state import load_signal
from interactive_brokers_platform.application.v2_pilot_wiring import CONTROL_TOKEN_ENV, PilotWiring
from interactive_brokers_platform.application.v2_pilot_wiring_config import (
    PREFIX, REGISTRATION, PilotWiringError, load_deployment,
)
from interactive_brokers_platform.entrypoints import v2_pilot_register_route as route
from tests.pilot_live_support import Harness, initial_signal
from tests.test_v2_paper_execute_route import _group
from tests.test_v2_pilot_config import LIMITS, NOW
from tests.test_v2_pilot_execute_route import _settings
from tests.test_v2_pilot_observe_route import CLAIMS, HEADERS, REPORTS, check_call, pin_route_approvals
from tests.test_v2_pilot_wiring import B, DOCS, _lease
from tests.test_v2_pre_submit_guard import _FakeGcsBucket

PATH = "/v2-pilot-register"
FLAG = PREFIX + "REGISTER_ENABLED"
CANDIDATES = PREFIX + "REGISTRATION_CANDIDATES"
PIN = PREFIX + "REGISTRATION_SHA256"


def _settings_for(mode):
    return _settings(mode) | {
        PREFIX + mode.upper() + "_ENABLED": "false", FLAG: "true", PIN: None,
        CANDIDATES: B + mode + "/candidates/",
    }


@pytest.mark.parametrize("mode", ["paper", "live"])
@pytest.mark.parametrize("override", [
    {FLAG: None}, {FLAG: "false"}, {FLAG: "True"}, {FLAG: "true "},
    {"K_SERVICE": "other"}, {PREFIX + "SERVICE_NAME": "other"},
])
def test_route_requires_exact_switch_and_bound_service(strategy_module_factory, mode, override):
    main = strategy_module_factory(**(_settings_for(mode) | override))
    assert PATH not in {rule.rule for rule in main.app.url_map.iter_rules()}


def _provision(deployment):
    profile = deployment.binding.strategy_id
    store = ExecutionMarkerStore(local_dir=None, cloud_prefix_uri=deployment.namespace.execution_marker)
    initialize_writer_ownership(AccountSubmissionSession(
        store, broker="ibkr", account_id=deployment.namespace.account_id, owner_id=profile, profile=profile,
        intent_id="a" * 64, release_id="b" * 64, writer_identity=deployment.writer_identity,
    ))


@pytest.fixture
def service(request, monkeypatch, strategy_module_factory):
    mode = getattr(request, "param", "paper")
    pilot = Harness(monkeypatch, paper=mode == "paper")
    account = pilot.ns.account_id
    limits = dict(LIMITS, fuse_source=B + mode + "/fuse", calendar_version=version("pandas_market_calendars"))
    data = json.dumps(limits).encode()
    docs = DOCS | {"pilot-execution-limits.v1": data}
    settings = _settings_for(mode) | {
        PREFIX + "LIMITS_SHA256": sha256(data).hexdigest(), PREFIX + "ACCOUNT_ID": account,
        PREFIX + "LEASE_STATE": _lease(B + mode + "/marker", account), "IB_ACCOUNT_GROUP_CONFIG_JSON": _group(account, mode),
        CONTROL_TOKEN_ENV: None if mode == "paper" else "<test>", "TIINGO_API_KEY": "<test>",
    }
    main = strategy_module_factory(**settings)
    monkeypatch.setitem(sys.modules, "ib_insync", ib_insync)
    monkeypatch.setitem(sys.modules, "pandas_market_calendars", pandas_market_calendars)
    deployment = load_deployment()
    _provision(deployment)
    bucket = _FakeGcsBucket()
    monkeypatch.setattr(GcsPilotCapStateStore, "_get_client", lambda _: SimpleNamespace(bucket=lambda name: bucket))
    monkeypatch.setattr(status, "_SOURCES", {})
    monkeypatch.setattr(status, "flex_readers", lambda *_: (pilot.runtime.read_flex, pilot.ib.confirmations))
    monkeypatch.setattr(route, "read_gcs_object", lambda uri: docs[uri.removeprefix(deployment.approval_prefix)])
    monkeypatch.setattr(route, "_utc_now", lambda: NOW)
    assemble = route.build_registration_runtime
    monkeypatch.setattr(route, "build_registration_runtime", lambda *args, **kw: replace(
        assemble(*args, **kw), monotonic=pilot.runtime.monotonic,
    ))
    monkeypatch.setattr(main, "get_ib_host", Mock(return_value="synthetic"))
    pilot.ib.client = SimpleNamespace(port=main.IB_PORT, clientId=main.IB_CLIENT_ID)
    monkeypatch.setattr(pilot.ib, "disconnect", Mock(), raising=False)
    connect = Mock(return_value=pilot.ib)
    monkeypatch.setattr(route, "connect_ib", connect)
    verifier, storage = Mock(return_value=CLAIMS), Mock()
    monkeypatch.setattr(auth.id_token, "verify_oauth2_token", verifier)
    monkeypatch.setattr(auth.storage, "Client", storage)
    signals = Mock(side_effect=AssertionError)
    monkeypatch.setattr(PilotWiring, "signals", signals)
    days = inputs.sessions(NOW.date())[-201:-1]
    prices = Mock(return_value=dict.fromkeys(days, 100.0))
    monkeypatch.setattr(inputs, "_prices", prices)
    client = main.app.test_client()
    blob = storage.return_value.bucket.return_value.blob
    return SimpleNamespace(
        main=main, client=client, post=lambda: client.post(PATH, headers=HEADERS, json={}),
        pilot=pilot, deployment=deployment, docs=docs, connect=connect, signals=signals,
        bucket=bucket, blob=blob, upload=blob.return_value.upload_from_string,
        verifier=verifier, days=days, prices=prices,
    )


def test_oidc_empty_body_mode_and_lock_precede_state_reads(monkeypatch, service):
    client, lock = service.client, service.main.STRATEGY_RUN_LOCK
    read = Mock(side_effect=AssertionError)
    monkeypatch.setattr(route.PilotStore, "load", read)
    assert client.get(PATH).status_code == 405
    assert client.post(PATH, json={}).status_code == 403
    service.verifier.return_value = CLAIMS | {"sub": "other"}
    assert service.post().status_code == 403
    service.blob.assert_not_called()
    service.verifier.return_value = CLAIMS
    for body in ({"step": "register"}, {"digest": "a" * 64}, [], None):
        result = client.post(PATH, headers=HEADERS, json=body)
        assert result.status_code == 400
        check_call(service.blob, result, "register-capture", "bad_request")
        service.blob.reset_mock()
    result = client.post(PATH + "?mode=live", headers=HEADERS, json={})
    assert result.status_code == 400
    check_call(service.blob, result, "register-capture", "bad_request")
    service.blob.reset_mock()
    with lock:
        result = service.post()
        assert result.status_code == 409
        check_call(service.blob, result, "register-capture", "busy")
        service.blob.reset_mock()
        assert lock.locked()
    monkeypatch.setenv(FLAG, "false")
    result = service.post()
    assert result.status_code == 404
    check_call(service.blob, result, "register-capture", "config_invalid")
    read.assert_not_called()
    service.connect.assert_not_called()


@pytest.mark.parametrize("failure", ["account", "multiple", "release", "client_id"])
def test_preflight(monkeypatch, service, failure):
    main = service.main
    if failure == "release":
        target = replace(main.RUNTIME_SETTINGS.runtime_target, strategy_release=None)
        monkeypatch.setattr(main, "RUNTIME_SETTINGS", replace(main.RUNTIME_SETTINGS, runtime_target=target))
    elif failure == "client_id":
        monkeypatch.setattr(main, "IB_CLIENT_ID", 0)
    else:
        monkeypatch.setattr(main, "ACCOUNT_IDS", ["other"] if failure == "account" else main.ACCOUNT_IDS * 2)
    result = service.post()
    assert result.status_code == 503
    if failure == "client_id":
        check_call(service.blob, result, "register-capture", "error", exception="PilotWiringError")
    else:
        check_call(service.blob, result, "register-capture", "config_invalid")
    service.connect.assert_not_called()
    assert not main.STRATEGY_RUN_LOCK.locked()


@pytest.mark.parametrize("prefix", [
    None, B + "no-slash", B + "paper/", B + "paper/marker/sub/", B + "paper/approvals/",
    B + "paper/baseline/", B + "live/capital.initialized/", REPORTS + "sub/",
    B + "paper/receipts/", B + "paper/receipts/sub/", B + "legacy/state/",
])
def test_candidates_must_be_isolated(monkeypatch, service, prefix):
    monkeypatch.setenv(PREFIX + "OBSERVE_REPORTS", REPORTS)
    monkeypatch.setenv("IBKR_V2_PAPER_STATE_GCS_URI", B + "legacy/state")
    if prefix is None:
        monkeypatch.delenv(CANDIDATES)
    else:
        monkeypatch.setenv(CANDIDATES, prefix)
    with pytest.raises(PilotWiringError) as caught:
        load_deployment()
    result = service.post()
    assert result.status_code == 503
    if prefix is not None and prefix.endswith("/"):
        assert caught.value.reason in {"namespace_overlap", "legacy_namespace_overlap"}
    service.upload.assert_not_called()
    service.connect.assert_not_called()


@pytest.mark.parametrize("pinned", [False, True])
def test_existing_baseline_stops_before_lease_or_gateway(monkeypatch, service, pinned):
    if pinned:
        monkeypatch.setenv(PIN, "a" * 64)
    assert route.PilotStore(service.deployment.namespace.baseline_state).compare_and_set("{}", 0)
    before = dict(service.pilot.objects)
    result = service.post()
    assert result.status_code == 409 and result.json == {"error": "already_registered"}
    assert service.pilot.objects == before and service.bucket.generations == {"paper/baseline": 1}
    service.connect.assert_not_called()
    check_call(service.blob, result, "register-already", "already_registered")


def test_first_session_after_weekend_refuses_capture(monkeypatch, service):
    pin_route_approvals(monkeypatch, route, extended=True)
    monkeypatch.setattr(route, "_utc_now", lambda: NOW.replace(month=11, day=2))
    result = service.post()
    assert result.json == {"status": "blocked", "reasons": ["PILOT_REGISTRATION_MONTH_START"]}
    service.connect.assert_not_called()
    check_call(service.blob, result, "register-capture", "blocked", received=NOW.replace(month=11, day=2))


def test_capture_bytes_are_opaque_and_lease_held(monkeypatch, service):
    text = '{ "synthetic": "\u00e9" }\n'

    def capture(runtime, initial):
        assert service.main.STRATEGY_RUN_LOCK.locked()
        assert json.loads(service.pilot.objects[runtime.lease_state])["state"] == "held"
        assert not runtime.guard.paper_enabled and not runtime.guard.pilot_live_enabled
        return text

    monkeypatch.setattr(route, "capture", capture)
    result = service.post()
    assert result.json == {"status": "captured", "digest": sha256(text.encode()).hexdigest()}
    assert check_call(service.blob, result, "register-capture", "captured", artifact="paper/candidates/") == text.encode()
    assert json.loads(service.pilot.objects[service.deployment.lease_state])["state"] == "released"


def _capture_and_pin(monkeypatch, service):
    result = service.post()
    assert result.status_code == 200, result.json
    mode = service.deployment.mode
    payload = check_call(service.blob, result, "register-capture", "captured", mode=mode, artifact=mode + "/candidates/")
    digest = sha256(payload).hexdigest()
    assert result.json == {"status": "captured", "digest": digest}
    assert service.connect.call_args.kwargs["readonly"] is True
    assert not service.bucket.documents
    service.docs[REGISTRATION] = payload
    monkeypatch.setenv(PIN, digest)
    service.blob.reset_mock()
    return digest


@pytest.mark.parametrize("service", ["paper", "live"], indirect=True)
@pytest.mark.parametrize("close,regime", [(90., False), (100., True), (110., True)])
def test_owner_sequence_with_execution_off(monkeypatch, service, close, regime):
    service.prices.return_value[service.days[-1]] = close
    service.pilot.ib.values["NetLiquidation"].value = "999.99"
    digest = _capture_and_pin(monkeypatch, service)
    candidate = json.loads(service.docs[REGISTRATION])
    assert candidate["measured_nav_usd"] == "999.99"
    initial = initial_signal(regime=regime)
    assert candidate["initial_signal"] == initial.encode()
    service.pilot.ib.values["NetLiquidation"].value = "1000"
    result = service.post()
    assert result.status_code == 200
    assert result.json == {
        "status": "completed", "reasons": [], "signal_date": NOW.date().isoformat(), "risk_tier": initial.risk_tier,
    }
    assert service.pilot.ns.account_id.encode() not in result.data
    mode = service.deployment.mode
    receipt = json.loads(check_call(service.blob, result, "register-register", "registered",
                                    mode=mode, artifact=mode + "/receipts/"))
    service.blob.reset_mock()
    assert receipt["status"] == "completed" and receipt["approval_id"] == LIMITS["approval_id"]
    _check_registered_state(service, initial, digest)
    repeat = service.post()
    assert repeat.status_code == 409
    check_call(service.blob, repeat, "register-already", "already_registered", mode=mode)
    service.prices.assert_called_once_with("SPY", service.days[0], service.days[-1], "<test>")
    assert service.pilot.ib.disconnect.call_count == 2 and not service.pilot.ib.writes
    service.signals.assert_not_called()


def _check_registered_state(service, initial, digest):
    ns = service.deployment.namespace
    baseline, generation = load(ns.baseline_state)
    assert baseline and baseline.registration_sha256 == digest and generation == 1
    assert load_signal(ns.signal_state, digest, initial.risk_tier) == (initial, 1)
    assert route.PilotStore(ns.capital_state).load()[1] == 1


@pytest.mark.parametrize("failure", ["bytes", "date"])
def test_registration_refuses_changed_bytes_or_another_session(monkeypatch, service, failure):
    _capture_and_pin(monkeypatch, service)
    reads = service.pilot.ib.refreshes
    if failure == "bytes":
        service.docs[REGISTRATION] += b" "
    else:
        # A canonical, correctly pinned prior-session approval, observed before today.
        payload = service.docs[REGISTRATION].replace(b"2026-12-07", b"2026-12-04").replace(b"2026-12-08", b"2026-12-07")
        service.docs[REGISTRATION] = payload
        monkeypatch.setenv(PIN, sha256(payload).hexdigest())
    result = service.post()
    assert result.json["status"] == "blocked" and result.json["reasons"] == [REVIEW]
    payload = check_call(service.blob, result, "register-register", "blocked", artifact="paper/receipts/")
    assert json.loads(payload)["status"] == "blocked"
    assert service.pilot.ib.refreshes == reads
    assert not service.bucket.documents and not service.pilot.ib.writes


def test_held_lease_prevents_capture(service):
    deployment = service.deployment
    runtime = replace(service.pilot.runtime, namespace=deployment.namespace, lease_state=deployment.lease_state)
    manager = route._manager(runtime, "other")
    lease = manager.acquire("other")
    result = service.post()
    assert result.status_code == 503
    manager.assert_held(lease)
    service.prices.assert_not_called()
    check_call(service.blob, result, "register-capture", "error", exception="AccountSubmissionError")
    assert not service.main.STRATEGY_RUN_LOCK.locked()


def test_gateway_account_mismatch_prevents_capture(service):
    service.pilot.ib.accounts = ["other"]
    result = service.post()
    assert result.status_code == 503
    assert service.pilot.ns.account_id.encode() not in result.data
    check_call(service.blob, result, "register-capture", "error", exception="PilotWiringError")
    service.pilot.ib.disconnect.assert_called_once()


def test_pin_requires_receipts_even_with_execution_disabled(monkeypatch, service):
    monkeypatch.setenv(PIN, "a" * 64)
    monkeypatch.delenv(PREFIX + "RECEIPTS")
    assert service.post().status_code == 503
    service.connect.assert_not_called()
    service.upload.assert_not_called()


@pytest.mark.parametrize("failure", ["calendar", "closed", "connect", "assembly", "disconnect", "candidate", "full"])
def test_registration_call_failures(monkeypatch, service, failure):
    error = TimeoutError("private " + service.pilot.ns.account_id)
    operation, received = "register-capture", NOW
    if failure == "calendar":
        monkeypatch.setattr(route, "resolve_market_session", lambda **kwargs: (None, error))
    elif failure == "closed":
        received = NOW.replace(hour=22)
        monkeypatch.setattr(route, "_utc_now", lambda: received)
    elif failure == "connect":
        service.connect.side_effect = error
    elif failure == "assembly":
        monkeypatch.setattr(route, "build_registration_runtime", Mock(side_effect=error))
    elif failure == "disconnect":
        service.pilot.ib.disconnect.side_effect = error
    else:
        if failure == "full":
            _capture_and_pin(monkeypatch, service)
            operation = "register-register"
        service.upload.side_effect = [error, None]
    result = service.post()
    assert result.status_code == (200 if failure == "closed" else 503)
    if failure in ("calendar", "closed"):
        service.connect.assert_not_called()
        outcome = "skipped_not_session" if failure == "closed" else "not_started"
        check_call(service.blob, result, operation, outcome, received=received)
    else:
        artifact = {"candidate": "paper/candidates/", "disconnect": "paper/candidates/", "full": "paper/receipts/"}
        check_call(service.blob, result, operation, "error", exception="TimeoutError",
                   artifact=artifact.get(failure), failed=failure in ("candidate", "full"))
    assert not service.main.STRATEGY_RUN_LOCK.locked()


@pytest.mark.parametrize("failure", ["receipt", "missing_prefix", "account_in_prefix", "account_in_candidate"])
def test_capture_call_receipt_failure_keeps_candidate(monkeypatch, service, failure):
    candidate = "paper/candidates/"
    if failure == "receipt":
        service.upload.side_effect = [None, TimeoutError("private")]
    elif failure == "account_in_prefix":
        monkeypatch.setenv(PREFIX + "RECEIPTS", B + "receipts/" + service.pilot.ns.account_id + "/")
    elif failure == "account_in_candidate":
        candidate += service.pilot.ns.account_id + "/"
        monkeypatch.setenv(CANDIDATES, B + candidate)
    else:
        monkeypatch.delenv(PREFIX + "RECEIPTS")
    result = service.post()
    assert result.status_code == 500 and result.json == {"error": "receipt_publish_failed"}
    assert service.upload.call_count == (2 if failure == "receipt" else 1)
    assert service.blob.call_args_list[0].args[0].startswith(candidate)
    assert json.loads(service.upload.call_args_list[0].args[0])["initial_signal"]
    service.connect.assert_called_once()
    assert not service.bucket.documents


@pytest.mark.parametrize("service", ["paper", "live"], indirect=True)
@pytest.mark.parametrize("peer", [False, True])
def test_lowercase_account_in_candidate_suppresses_only_call(monkeypatch, service, peer):
    namespace = service.deployment.peer_namespace if peer else service.deployment.namespace
    candidate = "candidates/" + namespace.account_id.lower() + "/"
    monkeypatch.setenv(CANDIDATES, B + candidate)
    result = service.post()
    assert result.status_code == 500 and result.json == {"error": "receipt_publish_failed"}
    service.upload.assert_called_once()
    assert service.blob.call_args.args[0].startswith(candidate)
    assert json.loads(service.upload.call_args.args[0])["initial_signal"]


@pytest.mark.parametrize("service", ["paper", "live"], indirect=True)
def test_capture_fuse_mismatch_survives_disconnect_error(monkeypatch, service):
    parent = B + "protected-fuse/"
    pin_route_approvals(monkeypatch, route, service.deployment.mode, fuse_source=parent + "current.json")
    monkeypatch.setenv(PREFIX + "RECEIPTS", parent)
    service.pilot.ib.disconnect.side_effect = OSError()
    result = service.post()
    assert result.status_code == 503 and result.json == {"error": "registration_failed"}
    service.pilot.ib.disconnect.assert_called_once()
    service.upload.assert_not_called()
