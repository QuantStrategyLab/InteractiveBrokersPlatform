"""Offline Scheduler requests against the deployed pilot Flask entry point."""

from dataclasses import asdict, replace
from datetime import date
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import ib_insync
import pandas_market_calendars
import pytest
from google.auth.credentials import AnonymousCredentials
from google.cloud.storage import Client as StorageClient
from quant_platform_kit.common.strategy_release import StrategyReleaseIdentity
from quant_platform_kit.risk.central_halt import build_halt_marker
from requests import Request, Response

from interactive_brokers_platform.entrypoints import v2_pilot_execute_route as route
from interactive_brokers_platform.application import v2_pilot_fuse as fuse
from interactive_brokers_platform.application import v2_pilot_route_auth as auth
from interactive_brokers_platform.application import v2_pilot_status
from interactive_brokers_platform.application.v2_pilot_rehearsal import (
    PilotCycleEvidence, PilotCycleReceipt, PilotOrderResult, PilotReconciliation,
)
from interactive_brokers_platform.application.v2_pilot_run_lease import PilotStore
from interactive_brokers_platform.application.v2_pilot_wiring_config import PREFIX, PilotWiringError
from interactive_brokers_platform.entrypoints.v2_pilot_live import run_pilot_live
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests.pilot_live_support import Harness
from tests.test_v2_paper_execute_route import _env, _group, _target
from tests.test_v2_pilot_config import ACCOUNT, NOW
from tests.test_v2_pilot_flex import SECRETS
from tests.test_v2_pilot_observe_route import AUDIENCE, CLAIMS, HEADERS, REPORTS, check_call, pin_route_approvals
from tests.test_v2_pilot_wiring import B, LIVE_ACCOUNT, PEER, env, live_env

PAPER = "/v2-pilot-paper"
LIVE = "/v2-pilot-live"
OBSERVE = "/v2-pilot-observe"
FUSE = "/v2-pilot-fuse"
RELEASE = StrategyReleaseIdentity("synthetic", "a"*64, "test", "b"*64, "c"*64, "d"*64, "e"*64, "2026-12-07")


def _settings(mode):
    paper = mode == "paper"
    target = json.loads(_target("live", False)) | dict(execution_environment=mode, strategy_release=RELEASE.to_dict())
    base = _env(
        K_SERVICE="pilot-" + mode, IB_GATEWAY_MODE=mode, IB_GATEWAY_PORT="4002" if paper else "4001",
        IBKR_V2_PAPER_EXECUTE_ENABLED="false", RUNTIME_TARGET_JSON=json.dumps(target),
        IB_ACCOUNT_GROUP_CONFIG_JSON=_group(ACCOUNT if paper else LIVE_ACCOUNT, mode),
    )
    return base | (env() if paper else live_env()) | SECRETS | {
        PREFIX + "OIDC_AUDIENCE": AUDIENCE, PREFIX + "CALLER_SUBJECTS": "scheduler",
        PREFIX + "REGISTRATION_SHA256": "c"*64, PREFIX + "RECEIPTS": B + mode + "/receipts/",
        PREFIX + mode.upper() + "_ENABLED": "true",
    }


@pytest.mark.parametrize("mode", ["paper", "live"])
@pytest.mark.parametrize("flag", [None, "false", " true", "True", "1"])
def test_switches_default_off_and_are_exact(strategy_module_factory, mode, flag):
    settings = _settings(mode)
    settings[PREFIX + mode.upper() + "_ENABLED"] = flag
    main = strategy_module_factory(**settings)
    assert {r.rule for r in main.app.url_map.iter_rules()} == {FUSE}


@pytest.mark.parametrize("mode,changes,expected", [
    ("paper", {}, {PAPER, OBSERVE, FUSE}),
    ("live", {}, {LIVE, FUSE}),
    ("paper", {"RUNTIME_TARGET_JSON": _target()}, {PAPER, OBSERVE, FUSE}),
    ("paper", {"IB_GATEWAY_PORT": "7497"}, {PAPER, OBSERVE, FUSE}),
    ("paper", {"IB_GATEWAY_PORT": "4001"}, {FUSE}),
    ("live", {"IB_GATEWAY_PORT": "7497"}, {FUSE}),
    ("live", {"IB_GATEWAY_PORT": "4002"}, {FUSE}),
    ("paper", {"K_SERVICE": "pilot-live"}, {FUSE}),
    ("live", {"K_SERVICE": "pilot-paper"}, {FUSE}),
    ("live", {"K_SERVICE": None}, {FUSE}),
    ("paper", {PREFIX + "SERVICE_NAME": "pilot-live"}, {FUSE}),
    ("live", {PREFIX + "SERVICE_NAME": "pilot-paper"}, {FUSE}),
    ("live", {PREFIX + "SERVICE_NAME": None}, set()),
    ("paper", {"RUNTIME_TARGET_JSON": _target("live", False)}, {FUSE}),
    ("live", {"RUNTIME_TARGET_JSON": _target()}, {FUSE}),
    ("live", {"IB_GATEWAY_MODE": "paper", "IB_ACCOUNT_GROUP_CONFIG_JSON": _group(ACCOUNT)}, {FUSE}),
    ("paper", {"IB_GATEWAY_MODE": "live", "IB_ACCOUNT_GROUP_CONFIG_JSON": _group(LIVE_ACCOUNT, "live")}, {FUSE}),
])
def test_only_bound_routes_even_with_all_switches_true(strategy_module_factory, mode, changes, expected):
    settings = _settings(mode) | {PREFIX + key + "_ENABLED": "true" for key in ("OBSERVE", "PAPER", "LIVE")}
    main = strategy_module_factory(**(settings | changes))
    paths = {r.rule for r in main.app.url_map.iter_rules()}
    assert paths == expected
    assert not {PAPER, LIVE} <= paths
    assert main.app.test_client().post("/run", json={}).status_code == 404


@pytest.fixture
def service(monkeypatch, strategy_module_factory, request):
    mode = getattr(request, "param", "paper")
    main = strategy_module_factory(**_settings(mode))
    monkeypatch.setitem(sys.modules, "pandas_market_calendars", pandas_market_calendars)
    monkeypatch.setattr(route, "_utc_now", lambda: NOW)
    monkeypatch.setattr(main, "get_ib_host", Mock(return_value="synthetic"))
    verifier = Mock(return_value=CLAIMS)
    monkeypatch.setattr(auth.id_token, "verify_oauth2_token", verifier)
    connect, storage = Mock(), Mock()
    monkeypatch.setattr(route, "connect_ib", connect)
    monkeypatch.setattr(auth.storage, "Client", storage)
    run, other = Mock(), Mock(side_effect=AssertionError)
    monkeypatch.setattr(route, "run_pilot_rehearsal", run if mode == "paper" else other)
    monkeypatch.setattr(route, "run_pilot_live", run if mode == "live" else other)
    reader = pin_route_approvals(monkeypatch, route, mode)
    return SimpleNamespace(reader=reader, main=main, client=main.app.test_client(), path="/v2-pilot-" + mode, mode=mode,
                           verifier=verifier, connect=connect, storage=storage, run=run, other=other,
                           blob=storage.return_value.bucket.return_value.blob)


@pytest.mark.parametrize("path", [PAPER, FUSE])
@pytest.mark.parametrize("bad", ["missing", "signature", "subject", "issuer", "audience"])
def test_auth_precedes_payload_and_deployment(monkeypatch, service, path, bad):
    publish = Mock()
    monkeypatch.setattr(fuse, "publish", publish)
    if bad == "signature":
        service.verifier.side_effect = ValueError("private")
    elif bad == "audience":
        monkeypatch.setenv(PREFIX + "OIDC_AUDIENCE", AUDIENCE + "/other")
        service.verifier.side_effect = lambda token, req, audience: CLAIMS if audience == AUDIENCE else None
    elif bad in ("subject", "issuer"):
        service.verifier.return_value = CLAIMS | {"sub" if bad == "subject" else "iss": "other"}
    response = service.client.post(path + "?mode=live", json={"mode": "live"},
                                   headers={} if bad == "missing" else HEADERS)
    assert response.status_code == 403 and b"private" not in response.data
    if bad == "audience":
        assert service.verifier.call_args.kwargs["audience"] == AUDIENCE + "/other"
    publish.assert_not_called()
    service.reader.assert_not_called()
    service.storage.assert_not_called()
    service.connect.assert_not_called()
    assert not service.main.STRATEGY_RUN_LOCK.locked()


@pytest.mark.parametrize("service", ["paper", "live"], indirect=True)
def test_fuse_authenticated_publication(monkeypatch, service):
    publish = Mock()
    monkeypatch.setattr(fuse, "publish", publish)
    response = service.client.post(FUSE, headers=HEADERS, json={})
    assert response.status_code == 200
    publish.assert_called_once()
    assert publish.call_args.args[0].deployment.mode == service.mode
    assert service.verifier.call_args.kwargs == {"audience": AUDIENCE}


def test_no_request_parameters_and_no_concurrent_entry(monkeypatch, service):
    client, lock = service.client, service.main.STRATEGY_RUN_LOCK
    assert client.get(PAPER).status_code == 405
    with lock:
        for body in ({"date": "2026-12-01"}, {"mode": "live"}, {"account": ACCOUNT},
                     {"symbols": []}, {"amount": 1}, [], 0, None):
            response = client.post(PAPER, headers=HEADERS, json=body)
            assert response.status_code == 400
            check_call(service.blob, response, "execute-paper", "bad_request")
            service.blob.reset_mock()
        response = client.post(PAPER + "?date=", headers=HEADERS, json={})
        assert response.status_code == 400
        check_call(service.blob, response, "execute-paper", "bad_request")
        service.blob.reset_mock()
        response = client.post(PAPER, headers=HEADERS, json={})
        assert response.status_code == 409
        check_call(service.blob, response, "execute-paper", "busy")
        service.blob.reset_mock()
        assert lock.locked()
    monkeypatch.setenv(PREFIX + "PAPER_ENABLED", "false")
    response = client.post(PAPER, headers=HEADERS, json={})
    assert response.status_code == 404
    check_call(service.blob, response, "execute-paper", "config_invalid")
    service.connect.assert_not_called()


@pytest.mark.parametrize("instant", [
    NOW.replace(day=6), NOW.replace(day=25), NOW.replace(hour=14), NOW.replace(hour=21),
    NOW.replace(month=11, day=27, hour=18),
])
def test_closed_session_validates_destination_only(monkeypatch, service, instant):
    monkeypatch.setattr(route, "_utc_now", lambda: instant)
    pin_route_approvals(monkeypatch, route, extended=True)
    load = Mock(wraps=route.load_deployment)
    monkeypatch.setattr(route, "load_deployment", load)
    result = service.client.post(PAPER, headers=HEADERS, json={})
    assert result.status_code == 200 and result.json == {"status": "skipped", "reasons": ["NOT_A_SESSION"]}
    load.assert_called_once_with()
    service.connect.assert_not_called()
    check_call(service.blob, result, "execute-paper", "skipped_not_session", received=instant)
    assert not service.main.STRATEGY_RUN_LOCK.locked()


@pytest.mark.parametrize("instant,expected", [
    (NOW.replace(day=7), date(2026, 12, 4)),
    (NOW.replace(day=28), date(2026, 12, 24)),
    (NOW.replace(month=9, day=8), date(2026, 9, 4)),
])
def test_signal_date_uses_preceding_xnys_close(monkeypatch, service, instant, expected):
    monkeypatch.setattr(route, "_utc_now", lambda: instant)
    pin_route_approvals(monkeypatch, route, extended=True)
    monkeypatch.setattr(route, "build_pilot_runtime", Mock())
    service.run.return_value = PilotCycleReceipt("blocked", ("STOP",), None, expected, "approval", "", "tier", "", None)
    result = service.client.post(PAPER, headers=HEADERS, json={})
    assert result.status_code == 200 and result.json["signal_date"] == expected.isoformat()
    assert service.run.call_args.kwargs["signal_date"] == expected


@pytest.mark.parametrize("prefix", [
    None, "", "file:///tmp/", "gs://example-bucket/", B + "receipts", B + "receipts//",
    B + "../receipts/", B + "paper/", B + "paper/marker/new/", B + "paper/approvals/",
    B + "live/capital.initialized/", REPORTS + "nested/", B + "legacy/state/",
])
def test_receipt_prefix_required_and_isolated(monkeypatch, service, prefix):
    monkeypatch.setenv(PREFIX + "OBSERVE_ENABLED", "true")
    monkeypatch.setenv(PREFIX + "OBSERVE_REPORTS", REPORTS)
    monkeypatch.setenv("IBKR_V2_PAPER_STATE_GCS_URI", B + "legacy/state")
    if prefix is None:
        monkeypatch.delenv(PREFIX + "RECEIPTS")
    else:
        monkeypatch.setenv(PREFIX + "RECEIPTS", prefix)
    response = service.client.post(PAPER, headers=HEADERS, json={})
    assert response.status_code == 503
    service.connect.assert_not_called()
    service.storage.assert_not_called()
    assert not service.main.STRATEGY_RUN_LOCK.locked()


@pytest.mark.parametrize("service", ["paper", "live"], indirect=True)
@pytest.mark.parametrize("reports,receipts", [
    (REPORTS, REPORTS), (REPORTS, REPORTS + "nested/"), (REPORTS + "nested/", REPORTS),
])
def test_disabled_observation_still_isolates_reports(monkeypatch, service, reports, receipts):
    monkeypatch.setenv(PREFIX + "OBSERVE_ENABLED", "false")
    monkeypatch.setenv(PREFIX + "OBSERVE_REPORTS", reports)
    monkeypatch.setenv(PREFIX + "RECEIPTS", receipts)
    with pytest.raises(PilotWiringError, match="namespace_overlap"):
        route.load_deployment()
    response = service.client.post(service.path, headers=HEADERS, json={})
    assert response.status_code == 503
    service.connect.assert_not_called()
    service.storage.assert_not_called()


@pytest.mark.parametrize("failure", ["release", "account", "multiple", "client_id", "calendar", "host"])
def test_failed_preflight_never_connects(monkeypatch, service, failure):
    main = service.main
    error = TimeoutError("private")
    if failure == "release":
        target = replace(main.RUNTIME_SETTINGS.runtime_target, strategy_release=None)
        monkeypatch.setattr(main, "RUNTIME_SETTINGS", replace(main.RUNTIME_SETTINGS, runtime_target=target))
    elif failure in ("account", "multiple"):
        monkeypatch.setattr(main, "ACCOUNT_IDS", [LIVE_ACCOUNT] if failure == "account" else [ACCOUNT, ACCOUNT])
    elif failure == "client_id":
        monkeypatch.setattr(main, "IB_CLIENT_ID", 0)
    elif failure == "calendar":
        monkeypatch.setattr(route, "resolve_market_session", Mock(return_value=(None, error)))
    else:
        main.get_ib_host.side_effect = error
    response = service.client.post(PAPER, headers=HEADERS, json={})
    config = failure in ("release", "account", "multiple")
    assert response.status_code == 503
    assert response.json == {"error": "execute_configuration_invalid" if config else "execute_not_started"}
    exception = {"client_id": "PilotWiringError", "host": "TimeoutError"}.get(failure)
    check_call(service.blob, response, "execute-paper", "config_invalid" if config else "not_started",
               exception=exception)
    if failure != "host":
        main.get_ib_host.assert_not_called()
    service.connect.assert_not_called()
    assert not main.STRATEGY_RUN_LOCK.locked()


def _receipt(status):
    order = PilotOrderResult((("risk", "allowed"),), "version", "reservation", "attempt", None, NOW, "Unknown")
    evidence = PilotCycleEvidence(
        "cycle", NOW.date(), 1, 1, 1, 0, NOW, NOW, 0.5, 0.2, NOW, (order,), 1,
        PilotReconciliation(orders="unresolved"), ("alert",),
    )
    reasons = {"completed": (), "blocked": ("STOP",), "unknown": ("PILOT_RECONCILIATION_REQUIRED",)}
    return PilotCycleReceipt(status, reasons[status], evidence if status == "unknown" else None,
                             date(2026, 12, 7), "approval", "strategy", "tier", "calendar", None)


@pytest.mark.parametrize("service", ["paper", "live"], indirect=True)
@pytest.mark.parametrize("status", ["completed", "blocked", "unknown"])
def test_bound_runtime_public_summary_and_full_create_only_receipt(monkeypatch, service, status):
    # Use the real assembly with synthetic approved documents and broker identity.
    main = service.main
    monkeypatch.setattr(v2_pilot_status, "_SOURCES", {})
    monkeypatch.setattr(v2_pilot_status, "load", lambda uri: (None, 0))
    ib = service.connect.return_value
    ib.client.port = main.IB_PORT
    ib.managedAccounts.return_value = main.ACCOUNT_IDS
    receipt = replace(_receipt(status), approval_id="approval-" + main.ACCOUNT_IDS[0])
    service.run.return_value = receipt
    result = service.client.post(service.path, headers=HEADERS, json={})
    assert result.status_code == (500 if status == "unknown" else 200), result.json
    expected = {"status": status, "reasons": list(receipt.reasons), "signal_date": "2026-12-07", "risk_tier": "tier"}
    if status == "unknown":
        expected["error"] = "execute_outcome_unknown"
    assert result.json == expected
    assert main.ACCOUNT_IDS[0].encode() not in result.data
    service.connect.assert_called_once_with("synthetic", main.IB_PORT, main.IB_CLIENT_ID,
                                            timeout=main.IB_CONNECT_TIMEOUT_SECONDS, readonly=False)
    service.run.assert_called_once()
    service.other.assert_not_called()
    runtime = service.run.call_args.kwargs["runtime"]
    assert runtime.release["strategy_release"] == RELEASE.to_dict()
    assert runtime.read_identity().broker is ib
    assert runtime.guard.mode == ("paper" if service.mode == "paper" else "pilot_live")
    assert service.run.call_args.kwargs["signal_date"] == receipt.signal_date
    bucket = service.storage.return_value.bucket
    assert [c.args for c in bucket.call_args_list] == [(B[5:-1],)] * 2
    payload = check_call(service.blob, result, "execute-" + service.mode, status, mode=service.mode,
                         artifact=service.mode + "/receipts/")
    assert json.loads(payload) == json.loads(json.dumps(asdict(receipt), default=lambda value: value.isoformat()))
    ib.disconnect.assert_called_once()
    assert not main.STRATEGY_RUN_LOCK.locked()


@pytest.mark.parametrize("service", ["paper", "live"], indirect=True)
@pytest.mark.parametrize("halt", [True, False])
def test_pre_submit_halt_and_post_ack_state_timeout(monkeypatch, service, halt):
    monkeypatch.setitem(sys.modules, "ib_insync", ib_insync)
    pilot = Harness(monkeypatch, paper=service.mode == "paper")
    pilot.initialize()
    monkeypatch.setattr(route, "build_pilot_runtime", Mock(return_value=pilot.runtime))
    service.run.side_effect = run_pilot_rehearsal if service.mode == "paper" else run_pilot_live
    place, load = pilot.ib.placeOrder, PilotStore.load

    def fail_once(store):
        monkeypatch.setattr(PilotStore, "load", load)
        raise TimeoutError()

    def accept_then_fail_read(*args):
        trade = place(*args)
        monkeypatch.setattr(PilotStore, "load", fail_once)
        return trade

    if halt:
        pilot.halt = build_halt_marker(halted=True, reason="review account " + pilot.ns.account_id, updated_at=NOW)
    else:
        monkeypatch.setattr(pilot.ib, "placeOrder", accept_then_fail_read)
    response = service.client.post(service.path, headers=HEADERS, json={})
    payload = check_call(service.blob, response, "execute-" + service.mode, "blocked" if halt else "unknown",
                         mode=service.mode, artifact=service.mode + "/receipts/")
    receipt = json.loads(payload)
    if halt:
        assert response.status_code == 200 and response.json["status"] == receipt["status"] == "blocked"
        assert response.json["reasons"] == ["CENTRAL_HALT"] and not pilot.ib.writes
        assert pilot.ns.account_id in receipt["reasons"][0] and pilot.ns.account_id.encode() not in response.data
    else:
        assert len(pilot.ib.writes) == 1
        [attempt] = pilot.risk.session.read_state()["attempts"].values()
        assert attempt["certainty"] == "KNOWN_PENDING"
        assert response.status_code == 500 and response.json["error"] == "execute_outcome_unknown"
        assert response.json["status"] == receipt["status"] == "unknown" and receipt["evidence"] is None
        assert response.json["reasons"] == receipt["reasons"] == ["STATE_UNAVAILABLE", "PILOT_RECONCILIATION_REQUIRED"]


def test_public_reason_code_boundaries(monkeypatch, service):
    monkeypatch.setattr(route, "build_pilot_runtime", Mock())
    reasons = ("A:one:two", "B_2" + "Z"*61, "Z"*65, "x", "1CODE", ":empty", "A-B", "A\n")
    service.run.return_value = replace(_receipt("blocked"), reasons=reasons)
    response = service.client.post(PAPER, headers=HEADERS, json={})
    assert response.json["reasons"] == ["A", reasons[1]] + ["PILOT_REASON_REDACTED"] * 6
    check_call(service.blob, response, "execute-paper", "blocked", artifact="paper/receipts/")


@pytest.mark.parametrize("failure", ["connect", "assembly", "run", "disconnect", "upload"])
def test_broker_uncertainty_never_retries_or_reports_zero(monkeypatch, service, failure):
    error = TimeoutError("private " + ACCOUNT)
    build = Mock()
    monkeypatch.setattr(route, "build_pilot_runtime", build)
    disconnect = service.connect.return_value.disconnect
    upload = service.storage.return_value.bucket.return_value.blob.return_value.upload_from_string
    service.run.return_value = _receipt("completed")
    {"connect": service.connect, "assembly": build, "run": service.run,
     "disconnect": disconnect, "upload": upload}[failure].side_effect = [error, None] if failure == "upload" else error
    response = service.client.post(PAPER, headers=HEADERS, json={})
    assert response.status_code == 500
    expected = {"error": "execute_outcome_unknown", "reasons": ["PILOT_RECONCILIATION_REQUIRED"]}
    if failure in ("upload", "disconnect"):
        expected["status"] = "completed"
    assert response.json == expected
    artifact = "paper/receipts/" if failure in ("upload", "disconnect") else None
    check_call(service.blob, response, "execute-paper", "unknown", exception="TimeoutError",
               artifact=artifact, failed=failure == "upload")
    service.connect.assert_called_once()
    assert service.run.call_count == int(failure not in ("connect", "assembly"))
    assert disconnect.call_count == int(failure != "connect")
    assert not service.main.STRATEGY_RUN_LOCK.locked()


@pytest.mark.parametrize("header", [
    "2026-12-07T20:15:00-05:00", "2026-12-08T01:15:00.123456789Z", "2026-02-30T00:00:00Z",
    "2026-12-08", "private " + ACCOUNT,
])
def test_scheduled_at_is_metadata_only_and_duplicate_slots_are_distinct(monkeypatch, service, header):
    instant = NOW.replace(hour=1)
    monkeypatch.setattr(route, "_utc_now", lambda: instant)
    headers = HEADERS | {"X-CloudScheduler-ScheduleTime": header}
    scheduled = header if header.startswith("2026-12-0") and "T" in header else None
    keys = set()
    for _ in range(2):
        result = service.client.post(PAPER, json={}, headers=headers)
        assert result.status_code == 200
        check_call(service.blob, result, "execute-paper", "skipped_not_session", received=instant, scheduled=scheduled)
        keys.add(service.blob.call_args.args[0])
        service.blob.reset_mock()
    assert len(keys) == 2
    service.connect.assert_not_called()


@pytest.mark.parametrize("status", ["completed", "unknown", "busy"])
def test_call_upload_failure_preserves_errors_and_never_retries(monkeypatch, service, status):
    monkeypatch.setattr(route, "build_pilot_runtime", Mock())
    upload = service.blob.return_value.upload_from_string
    failure = TimeoutError(ACCOUNT)
    if status == "busy":
        upload.side_effect = failure
        with service.main.STRATEGY_RUN_LOCK:
            result = service.client.post(PAPER, json={}, headers=HEADERS)
        assert result.status_code == 409 and result.json == {"error": "execute_busy"}
        upload.assert_called_once()
        service.connect.assert_not_called()
    else:
        upload.side_effect = [None, failure]
        service.run.return_value = _receipt(status)
        result = service.client.post(PAPER, json={}, headers=HEADERS)
        assert upload.call_count == 2 and result.status_code == 500
        assert result.json["error"] == ("receipt_publish_failed" if status == "completed" else "execute_outcome_unknown")
        service.run.assert_called_once()
    assert "/calls/" in service.blob.call_args.args[0]


@pytest.mark.parametrize("body,instant,status", [({}, NOW, 503), ({"extra": 1}, NOW, 400), ({}, NOW.replace(day=25), 500)])
def test_invalid_deployment_skips_call_receipt(monkeypatch, service, body, instant, status):
    monkeypatch.setattr(route, "_utc_now", lambda: instant)
    monkeypatch.delenv(PREFIX + "CAP_SHA256")
    result = service.client.post(PAPER, json=body, headers=HEADERS)
    assert result.status_code == status
    if status == 500:
        assert result.json == {"error": "receipt_publish_failed"}
    service.storage.assert_not_called()
    service.connect.assert_not_called()


def test_account_in_object_key_cannot_enter_call_receipt(monkeypatch, service):
    monkeypatch.setenv(PREFIX + "RECEIPTS", B + "receipts/" + ACCOUNT + "/")
    monkeypatch.setattr(route, "build_pilot_runtime", Mock())
    service.run.return_value = _receipt("completed")
    response = service.client.post(PAPER, json={}, headers=HEADERS)
    assert response.status_code == 500 and response.json == {"error": "receipt_publish_failed"}
    service.blob.assert_called_once()
    assert service.blob.call_args.args[0].startswith("receipts/" + ACCOUNT + "/")
    service.run.assert_called_once()


def test_storage_client_does_not_retry_call_upload(monkeypatch, service):
    monkeypatch.setattr(route, "_utc_now", lambda: NOW.replace(day=25))
    pin_route_approvals(monkeypatch, route, extended=True)
    posts = []

    def send(method, url, **kwargs):
        response = Response()
        response.request = Request(method, url).prepare()
        response._content = b"{}"
        response.status_code = 200
        if method == "POST":
            posts.append(url)
            if len(posts) == 1:
                response.status_code = 503
        return response

    transport = Mock()
    transport.request.side_effect = send
    service.storage.return_value = StorageClient(project="synthetic", credentials=AnonymousCredentials(), _http=transport)
    result = service.client.post(PAPER, json={}, headers=HEADERS)
    assert len(posts) == 1 and "ifGenerationMatch=0" in posts[0]
    assert result.status_code == 500 and result.json == {"error": "receipt_publish_failed"}


@pytest.mark.parametrize("peer", [
    None, {}, {k: v for k, v in PEER.items() if k != "execution_marker"}, dict(PEER, execution_marker=""),
    dict(PEER, gateway_session=" "), dict(PEER, account_id=""),
])
def test_incomplete_peer_cannot_authorize_call_destination(monkeypatch, service, peer):
    if not peer or not peer.get("execution_marker"):
        monkeypatch.setenv(PREFIX + "RECEIPTS", PEER["execution_marker"] + "/receipts/")
    if peer is None:
        monkeypatch.delenv(PREFIX + "PEER_NAMESPACE_JSON")
    else:
        monkeypatch.setenv(PREFIX + "PEER_NAMESPACE_JSON", json.dumps(peer))
    result = service.client.post(PAPER, json={}, headers=HEADERS)
    assert result.status_code == 503 and result.json == {"error": "execute_not_started"}
    service.storage.assert_not_called()
    service.connect.assert_not_called()


def test_account_binding_refusal_cannot_publish_under_runtime_account(monkeypatch, service):
    runtime_account = "DU" + "9" * 7
    monkeypatch.setattr(service.main, "ACCOUNT_IDS", [runtime_account])
    monkeypatch.setenv(PREFIX + "RECEIPTS", B + "receipts/" + runtime_account + "/")
    result = service.client.post(PAPER, json={}, headers=HEADERS)
    assert result.status_code == 503 and result.json == {"error": "execute_configuration_invalid"}
    service.storage.assert_not_called()


@pytest.mark.parametrize("service", ["paper", "live"], indirect=True)
@pytest.mark.parametrize("account", [ACCOUNT, LIVE_ACCOUNT, ACCOUNT.lower(), LIVE_ACCOUNT.lower()])
def test_holiday_call_prefix_excludes_both_accounts(monkeypatch, service, account):
    monkeypatch.setattr(route, "_utc_now", lambda: NOW.replace(day=25))
    pin_route_approvals(monkeypatch, route, service.mode, extended=True)
    monkeypatch.setenv(PREFIX + "RECEIPTS", B + "receipts/" + account + "/")
    result = service.client.post(service.path, json={}, headers=HEADERS)
    assert result.status_code == 500 and result.json == {"error": "receipt_publish_failed"}
    service.storage.assert_not_called()
    service.connect.assert_not_called()


@pytest.mark.parametrize("path", [
    "paper/capital.initialized", "live/capital.initialized", "live/marker", "legacy/state",
    "legacy/state.scaling.json", "legacy/claims", "legacy/halt",
])
def test_early_call_checks_protected_objects_without_preflight(monkeypatch, service, path):
    monkeypatch.setenv("IBKR_V2_PAPER_STATE_GCS_URI", B + "legacy/state")
    monkeypatch.setenv("IBKR_V2_PAPER_CLAIM_GCS_PREFIX", B + "legacy/claims/")
    monkeypatch.setenv("IBKR_V2_PAPER_HALT_MARKER_GCS_URI", B + "legacy/halt")
    monkeypatch.setenv(PREFIX + "RECEIPTS", B + path + "/receipts/")
    result = service.client.post(PAPER, json={"unexpected": True}, headers=HEADERS)
    assert result.status_code == 400
    service.storage.assert_not_called()


@pytest.mark.parametrize("key,value", [
    (PREFIX + "LEASE_STATE", B + "paper/wrong-lease"),
    (PREFIX + "SIGNAL_STATE", PEER["signal_state"]),
    ("IBKR_V2_PAPER_STATE_GCS_URI", PEER["capital_state"]),
])
def test_execution_isolation_refusal_skips_even_disjoint_receipts(monkeypatch, service, key, value):
    monkeypatch.setenv(key, value)
    result = service.client.post(PAPER, json={}, headers=HEADERS)
    assert result.status_code == 503 and result.json == {"error": "execute_not_started"}
    service.storage.assert_not_called()
    service.connect.assert_not_called()


@pytest.mark.parametrize("disconnect_error", [False, True])
def test_later_refusal_cannot_change_valid_destination(monkeypatch, service, disconnect_error):
    events = Mock()
    events.attach_mock(service.reader, "read")
    events.attach_mock(service.connect, "connect")

    def refuse(*args, **kwargs):
        monkeypatch.setenv(PREFIX + "RECEIPTS", B + "other/")
        raise PilotWiringError("fuse_binding_mismatch")

    monkeypatch.setattr(route, "build_pilot_runtime", refuse)
    if disconnect_error:
        service.connect.return_value.disconnect.side_effect = OSError()
    result = service.client.post(PAPER, json={}, headers=HEADERS)
    assert result.status_code == 500 and result.json["error"] == "execute_outcome_unknown"
    assert [event[0] for event in events.mock_calls if event[0] in ("read", "connect")] == ["read", "read", "connect"]
    check_call(service.blob, result, "execute-paper", "unknown",
               exception="OSError" if disconnect_error else "PilotWiringError")
    service.connect.return_value.disconnect.assert_called_once()


def test_fuse_mismatch_and_disconnect_error_cannot_enable_receipts(monkeypatch, service):
    parent = B + "protected-fuse/"
    pin_route_approvals(monkeypatch, route, fuse_source=parent + "current.json")
    monkeypatch.setenv(PREFIX + "RECEIPTS", parent)
    monkeypatch.setattr(v2_pilot_status, "_SOURCES", {})
    monkeypatch.setattr(v2_pilot_status, "load", lambda uri: (None, 0))
    ib = service.connect.return_value
    ib.client.port = service.main.IB_PORT
    ib.managedAccounts.return_value = service.main.ACCOUNT_IDS
    refusals = []

    def disconnect():
        refusals.append(getattr(sys.exception(), "reason", None))
        monkeypatch.setenv(PREFIX + "FUSE_URI", parent + "current.json")
        monkeypatch.setenv(PREFIX + "RECEIPTS", B + "paper/receipts/")
        raise OSError()

    ib.disconnect.side_effect = disconnect
    result = service.client.post(PAPER, json={}, headers=HEADERS)
    assert result.status_code == 500 and result.json["error"] == "execute_outcome_unknown"
    ib.disconnect.assert_called_once()
    assert refusals == ["fuse_binding_mismatch"]
    service.storage.assert_not_called()
    service.run.assert_not_called()
