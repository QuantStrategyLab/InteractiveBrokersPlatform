"""Offline first-session ops calls with real approvals, leases and state."""

from dataclasses import replace
from datetime import date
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
from interactive_brokers_platform.application.v2_pilot_signal_state import SignalState, load_signal
from interactive_brokers_platform.application.v2_pilot_wiring import CONTROL_TOKEN_ENV, PilotWiring
from interactive_brokers_platform.application.v2_pilot_wiring_config import (
    PREFIX, REGISTRATION, PilotWiringError, load_deployment,
)
from interactive_brokers_platform.entrypoints import v2_pilot_register_route as route
from tests.pilot_live_support import Harness, initial_signal
from tests.test_v2_paper_execute_route import _group
from tests.test_v2_pilot_config import LIMITS, NOW
from tests.test_v2_pilot_execute_route import _settings
from tests.test_v2_pilot_observe_route import CLAIMS, HEADERS, REPORTS, check_call
from tests.test_v2_pilot_wiring import B, DOCS, _lease
from tests.test_v2_pre_submit_guard import _FakeGcsBucket

OPS_CLAIMS = CLAIMS | {"sub": "ops"}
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
    reader = Mock(side_effect=lambda uri: docs[uri.removeprefix(deployment.approval_prefix)])
    monkeypatch.setattr(route, "read_gcs_object", reader)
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
    verifier, storage = Mock(return_value=OPS_CLAIMS), Mock()
    monkeypatch.setattr(auth.id_token, "verify_oauth2_token", verifier)
    monkeypatch.setattr(auth.storage, "Client", storage)
    signals = Mock(side_effect=AssertionError)
    monkeypatch.setattr(PilotWiring, "signals", signals)
    inputs.signal_inputs.cache_clear()
    days = inputs.sessions(NOW.date())
    prices = Mock(return_value=dict.fromkeys(days, 100.0))
    prices.return_value[date(2026, 10, 30)] = 110.
    monkeypatch.setattr(inputs, "_prices", prices)
    client = main.app.test_client()
    blob = storage.return_value.bucket.return_value.blob
    return SimpleNamespace(
        main=main, client=client, post=lambda: client.post(PATH, headers=HEADERS, json={}),
        pilot=pilot, deployment=deployment, docs=docs, connect=connect, signals=signals,
        bucket=bucket, blob=blob, upload=blob.return_value.upload_from_string,
        verifier=verifier, days=days, prices=prices, reader=reader,
    )


def test_oidc_empty_body_mode_and_lock_precede_storage(monkeypatch, service):
    client, lock = service.client, service.main.STRATEGY_RUN_LOCK
    read = Mock(side_effect=AssertionError)
    monkeypatch.setattr(route.PilotStore, "load", read)
    assert client.get(PATH).status_code == 405
    assert client.post(PATH, json={}).status_code == 403
    service.verifier.return_value = CLAIMS | {"sub": "other"}
    assert service.post().status_code == 403
    service.verifier.return_value = OPS_CLAIMS
    for body in ({"step": "register"}, {"digest": "a" * 64}, [], None):
        assert client.post(PATH, headers=HEADERS, json=body).status_code == 400
    assert client.post(PATH + "?mode=live", headers=HEADERS, json={}).status_code == 400
    with lock:
        assert service.post().status_code == 409
        assert lock.locked()
    monkeypatch.setenv(FLAG, "false")
    assert service.post().status_code == 404
    read.assert_not_called()
    service.reader.assert_not_called()
    service.upload.assert_not_called()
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
    assert service.post().status_code == 503
    service.upload.assert_not_called()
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
    service.upload.assert_not_called()


def test_first_session_after_weekend_reaches_capture(monkeypatch, service):
    monkeypatch.setattr(route, "_utc_now", lambda: NOW.replace(month=11, day=2))
    # The synthetic approval window is in December.
    monkeypatch.setattr(route, "build_registration_runtime", Mock())
    capture = Mock(return_value=({"status": "captured"}, 200))
    monkeypatch.setattr(route, "_capture", capture)
    assert service.post().json == {"status": "captured"}
    assert capture.call_args.args[1] == date(2026, 11, 2)
    service.connect.assert_called_once()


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
    end = date(2026, 11, 30)
    service.prices.return_value[end] = close
    service.prices.return_value[date(2026, 12, 7)] = 20. if regime else 200.
    service.pilot.ib.values["NetLiquidation"].value = "999.99"
    digest = _capture_and_pin(monkeypatch, service)
    assert service.reader.call_count == 8
    service.reader.reset_mock()
    candidate = json.loads(service.docs[REGISTRATION])
    assert candidate["measured_nav_usd"] == "999.99"
    initial = SignalState.decode(candidate["initial_signal"])
    assert initial.weights and initial.regime_risk_on is regime
    assert initial == replace(initial_signal(regime=regime), prior_regime_risk_on=True,
                              last_rebalance_signal_date=end, weights=initial.weights, initial_build="pending")
    service.pilot.ib.values["NetLiquidation"].value = "1000"
    result = service.post()
    assert result.status_code == 200
    assert result.json == {
        "status": "completed", "reasons": [], "signal_date": NOW.date().isoformat(), "risk_tier": initial.risk_tier,
    }
    assert service.pilot.ns.account_id.encode() not in result.data
    assert service.reader.call_count == 8
    mode = service.deployment.mode
    receipt = json.loads(check_call(service.blob, result, "register-register", "registered",
                                    mode=mode, artifact=mode + "/receipts/"))
    assert receipt["call_id"] == json.loads(service.upload.call_args.args[0])["call_id"]
    assert receipt["evidence"]["count_states"]["planned"] == "not_checked"
    assert receipt["evidence"]["place_calls"] == receipt["evidence"]["cancel_calls"] == 0
    service.blob.reset_mock()
    assert receipt["status"] == "completed" and receipt["approval_id"] == LIMITS["approval_id"]
    assert service.connect.call_args.kwargs["readonly"] is True
    _check_registered_state(service, initial, digest)
    _check_repeat_registration(service)
    service.prices.assert_any_call("SPY", service.days[0], end, "<test>")
    assert [c.args[0] for c in service.prices.call_args_list] == list(inputs.SYMBOLS)
    assert all(c.args[2] == end for c in service.prices.call_args_list)
    assert service.pilot.ib.disconnect.call_count == 2 and not service.pilot.ib.writes
    service.signals.assert_not_called()


def _check_repeat_registration(service):
    repeat = service.post()
    assert repeat.status_code == 409
    service.upload.assert_not_called()
    assert service.reader.call_count == 10  # Check both deployment pins for a pending renewal.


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
    assert json.loads(payload)["evidence"]["count_states"]["unresolved"] == "unknown"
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
    service.upload.assert_not_called()
    assert not service.main.STRATEGY_RUN_LOCK.locked()


def test_gateway_account_mismatch_prevents_capture(service):
    service.pilot.ib.accounts = ["other"]
    result = service.post()
    assert result.status_code == 503
    assert service.pilot.ns.account_id.encode() not in result.data
    service.upload.assert_not_called()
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
    if failure == "calendar":
        monkeypatch.setattr(route, "resolve_market_session", lambda **kwargs: (None, error))
    elif failure == "closed":
        monkeypatch.setattr(route, "_utc_now", lambda: NOW.replace(hour=22))
    elif failure == "connect":
        service.connect.side_effect = error
    elif failure == "assembly":
        monkeypatch.setattr(route, "build_registration_runtime", Mock(side_effect=error))
    elif failure == "disconnect":
        service.pilot.ib.disconnect.side_effect = error
    else:
        if failure == "full":
            _capture_and_pin(monkeypatch, service)
        service.upload.side_effect = error
    result = service.post()
    assert result.status_code == (200 if failure == "closed" else 503)
    if failure in ("calendar", "closed"):
        service.connect.assert_not_called()
    if failure == "disconnect":
        check_call(service.blob, result, "register-capture", "error", exception="TimeoutError",
                   artifact="paper/candidates/")
    elif failure in ("candidate", "full"):
        service.upload.assert_called_once()
        assert "/calls/" not in service.blob.call_args.args[0]
    else:
        service.upload.assert_not_called()
    assert not service.main.STRATEGY_RUN_LOCK.locked()


def test_capture_call_uses_candidate_prefix_without_receipts(monkeypatch, service):
    monkeypatch.delenv(PREFIX + "RECEIPTS")
    result = service.post()
    assert result.status_code == 200
    payload = check_call(service.blob, result, "register-capture", "captured", artifact="paper/candidates/")
    assert result.json == {"status": "captured", "digest": sha256(payload).hexdigest()}


@pytest.mark.parametrize("register", [False, True])
def test_call_upload_failure_keeps_registration_artifact(monkeypatch, service, register):
    if register:
        _capture_and_pin(monkeypatch, service)
    service.upload.side_effect = [None, TimeoutError("private")]
    result = service.post()
    assert result.status_code == 500 and result.json == {"error": "receipt_publish_failed"}
    assert service.upload.call_count == 2
    prefix = "paper/receipts/" if register else "paper/candidates/"
    assert service.blob.call_args_list[0].args[0].startswith(prefix)
    assert service.blob.call_args.args[0].startswith(prefix + "calls/")
    artifact = json.loads(service.upload.call_args_list[0].args[0])
    if register:
        assert artifact["status"] == "completed"
        assert route.PilotStore(service.deployment.namespace.baseline_state).load()[1] == 1
    else:
        assert artifact["initial_signal"] and not service.bucket.documents


@pytest.mark.parametrize("service", ["paper", "live"], indirect=True)
def test_first_cap_read_failure_stops_registration(monkeypatch, service, caplog):
    _capture_and_pin(monkeypatch, service)
    service.reader.reset_mock()
    read = service.reader.side_effect

    def fail_once(uri):
        service.reader.side_effect = read
        raise TimeoutError()

    service.reader.side_effect = fail_once
    result = service.post()
    assert result.status_code == 503 and result.json == {"error": "registration_failed"}
    assert [m.rsplit(" at=", 1)[0] for m in caplog.messages if m.startswith("pilot_register")] == [
        "pilot_register_failed error=PilotLimitError reason=PILOT_APPROVAL_INVALID"]
    service.reader.assert_called_once_with(service.deployment.approval_prefix + "pilot-live-cap.v1")
    service.upload.assert_not_called()
    assert not service.bucket.documents


def test_call_upload_failure_preserves_disconnect_error(service):
    service.pilot.ib.disconnect.side_effect = OSError()
    service.upload.side_effect = [None, TimeoutError()]
    result = service.post()
    assert result.status_code == 503 and result.json == {"error": "registration_failed"}
    assert service.upload.call_count == 2
    assert service.blob.call_args.args[0].startswith("paper/candidates/calls/")


def test_registration_retry_after_signal(monkeypatch, service):
    from datetime import timedelta
    from interactive_brokers_platform.application import v2_pilot_registration as registration

    digest = _capture_and_pin(monkeypatch, service)
    save = registration.save_signal
    now = NOW

    def slow(*args):
        nonlocal now
        save(*args)
        now += timedelta(seconds=12)

    with monkeypatch.context() as mp:
        mp.setattr(route, "_utc_now", lambda: now)
        mp.setattr(registration, "save_signal", slow)
        assert service.post().json["status"] == "blocked"
    ns = service.deployment.namespace
    baseline = load(ns.baseline_state)
    signal = route.PilotStore(ns.signal_state).load()
    assert baseline[0] and baseline[0].registration_sha256 == digest and signal[1] == 1
    assert not route.initialized(ns.capital_state)
    with monkeypatch.context() as mp:
        mp.setenv(PIN, "a" * 64)
        assert service.post().status_code == 409
    with monkeypatch.context() as mp:
        mp.setitem(service.docs, REGISTRATION, service.docs[REGISTRATION] + b" ")
        assert service.post().status_code == 409
    result = service.post()
    assert result.status_code == 200 and result.json["status"] == "completed", result.json
    assert route.initialized(ns.capital_state) and not service.pilot.ib.writes
    assert load(ns.baseline_state) == baseline and route.PilotStore(ns.signal_state).load() == signal
    assert service.post().status_code == 409
