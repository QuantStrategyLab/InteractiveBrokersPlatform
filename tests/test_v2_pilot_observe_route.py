"""Synthetic Scheduler, Gateway and create-only report publication."""

from hashlib import sha256
import json
import logging
import sys
from unittest.mock import AsyncMock, Mock

import ib_insync
import pandas_market_calendars

import pytest
from quant_platform_kit.ibkr import connection

from interactive_brokers_platform.application import v2_pilot_quotes
from interactive_brokers_platform.application import v2_pilot_route_auth as auth
from interactive_brokers_platform.entrypoints import v2_pilot_observe_route as route
from interactive_brokers_platform.application.v2_pilot_wiring_config import PREFIX, PilotWiringError, load_deployment
from tests.test_v2_paper_execute_route import _env, _group, _target
from tests.test_v2_pilot_config import ACCOUNT, NOW
from tests.test_v2_pilot_flex import SECRETS
from tests.test_v2_pilot_observe import _runtime
from tests.test_v2_pilot_wiring import B, env, live_env

PATH = "/v2-pilot-observe"
REPORTS = B + "reports/"
AUDIENCE = "https://synthetic.invalid"
HEADERS = {"Authorization": "Bearer synthetic"}
CLAIMS = {"iss": "https://accounts.google.com", "sub": "scheduler"}


def _settings(**changes):
    base = _env(K_SERVICE="pilot-paper", IB_GATEWAY_MODE="paper", IBKR_V2_PAPER_EXECUTE_ENABLED="false",
                IB_ACCOUNT_GROUP_CONFIG_JSON=_group(ACCOUNT))
    return base | env(OBSERVE_ENABLED="true", OBSERVE_REPORTS=REPORTS, OIDC_AUDIENCE=AUDIENCE,
                      CALLER_SUBJECTS="scheduler", REGISTRATION_SHA256="c"*64) | SECRETS | changes


@pytest.mark.parametrize("changes", [
    {PREFIX + "OBSERVE_ENABLED": flag} for flag in (None, "false", "True", " true", "1")
] + [
    {"K_SERVICE": "pilot-live"}, {PREFIX + "SERVICE_NAME": "pilot-live"},
    {"IB_ACCOUNT_GROUP_CONFIG_JSON": _group(mode="live"), "IB_GATEWAY_MODE": "live"},
    {"RUNTIME_TARGET_JSON": _target("live", False)},
])
def test_wrong_service_or_switch_never_registers(strategy_module_factory, changes):
    main = strategy_module_factory(**_settings(**changes))
    assert PATH not in {r.rule for r in main.app.url_map.iter_rules()}
    assert main.app.test_client().post(PATH, json={}).status_code == 404


@pytest.mark.parametrize("prefix", [None, "", "gs://example-bucket", B + "reports", B + "../reports/",
                                    B + "paper/", B + "paper/approvals/results/", B + "paper/marker/report/",
                                    B + "live/capital.initialized/", B + "legacy/state.scaling.json/"])
def test_report_destination_is_isolated(prefix):
    with pytest.raises(PilotWiringError):
        load_deployment(_settings(**{PREFIX + "OBSERVE_REPORTS": prefix, "IBKR_V2_PAPER_STATE_GCS_URI": B+"legacy/state"}))


def test_deployment_rejects_enabled_live():
    with pytest.raises(PilotWiringError, match="readonly_paper_required"):
        load_deployment(live_env() | {PREFIX+"OBSERVE_ENABLED": "true", PREFIX+"OBSERVE_REPORTS": REPORTS})


@pytest.fixture
def authorized(monkeypatch, strategy_module_factory):
    main = strategy_module_factory(**_settings())
    # The legacy HTTP fixture substitutes empty SDK and calendar modules.
    monkeypatch.setitem(sys.modules, "pandas_market_calendars", pandas_market_calendars)
    monkeypatch.setitem(sys.modules, "ib_insync", ib_insync)
    monkeypatch.setattr(v2_pilot_quotes, "_last_request", {})
    verifier = Mock(return_value=CLAIMS)
    monkeypatch.setattr(auth.id_token, "verify_oauth2_token", verifier)
    monkeypatch.setattr(main, "get_ib_host", lambda: "synthetic")
    monkeypatch.setattr(main, "IB_CONNECT_TIMEOUT_SECONDS", 2)
    monkeypatch.setattr(auth, "Request", Mock())
    return main, main.app.test_client(), verifier


@pytest.mark.parametrize("bad", ["header", "signature", "subject", "issuer", "audience", "subjects"])
def test_unauthorized_cannot_read(monkeypatch, authorized, bad):
    main, client, verifier = authorized
    connect = Mock(side_effect=AssertionError)
    monkeypatch.setattr(route, "connect_ib", connect)
    if bad == "signature":
        verifier.side_effect = ValueError("private")
    elif bad in ("subject", "issuer"):
        verifier.return_value = CLAIMS | {"sub" if bad == "subject" else "iss": "other"}
    elif bad in ("audience", "subjects"):
        monkeypatch.delenv(PREFIX + ("OIDC_AUDIENCE" if bad == "audience" else "CALLER_SUBJECTS"))
    response = client.post(PATH, json={}, headers={} if bad == "header" else HEADERS)
    assert response.status_code == 403 and b"private" not in response.data
    connect.assert_not_called()
    assert not main.STRATEGY_RUN_LOCK.locked()


def test_body_lock_and_service_recheck(monkeypatch, authorized):
    main, client, _ = authorized
    blocked = Mock(side_effect=AssertionError)
    monkeypatch.setattr(route, "_observe", blocked)
    assert client.get(PATH).status_code == 405
    assert client.post(PATH, headers=HEADERS).status_code == 400
    assert client.post(PATH, json={"account_id": ACCOUNT}, headers=HEADERS).status_code == 400
    assert client.post(PATH+"?target=other", json={}, headers=HEADERS).status_code == 400
    with main.STRATEGY_RUN_LOCK:
        assert client.post(PATH, json={}, headers=HEADERS).status_code == 409
    monkeypatch.setenv("K_SERVICE", "pilot-live")
    assert client.post(PATH, json={}, headers=HEADERS).status_code == 404
    blocked.assert_not_called()


@pytest.fixture
def inputs(monkeypatch, authorized):
    # Prepare synthetic state and decoder before replacing the entry's I/O.
    _, p, stream = _runtime(monkeypatch)
    monkeypatch.setattr(p.ib, "disconnect", Mock(), raising=False)
    monkeypatch.setattr(route, "_utc_now", lambda: NOW)
    build = route.build_observe_runtime
    monkeypatch.setattr(route, "build_observe_runtime", lambda wiring, **kw: build(
        wiring, monotonic=p.runtime.monotonic, **kw))
    monkeypatch.setattr(route, "read_gcs_object", lambda uri: p.docs[uri.rsplit("/", 1)[1]].encode())
    for key, value in dict(
        LIMITS_SHA256=sha256(p.docs["pilot-execution-limits.v1"].encode()).hexdigest(),
        CAP_SHA256=sha256(p.docs["pilot-live-cap.v1"].encode()).hexdigest(),
        TARGET_ID=p.target, CAPITAL_STATE=p.ns.capital_state, BASELINE_STATE=p.ns.baseline_state,
        SIGNAL_STATE=p.ns.signal_state,
    ).items():
        monkeypatch.setenv(PREFIX + key, value)
    storage = Mock()
    monkeypatch.setattr(auth.storage, "Client", storage)
    return p, stream, storage


@pytest.mark.parametrize("failure", [None, "upload", "pin", "account"])
def test_route_reads_only_and_creates_exact_report(monkeypatch, authorized, inputs, failure):
    main, client, verifier = authorized
    p, stream, storage = inputs
    connect = Mock(return_value=p.ib)
    monkeypatch.setattr(route, "connect_ib", connect)
    bucket = storage.return_value.bucket
    blob = bucket.return_value.blob
    upload = blob.return_value.upload_from_string
    if failure == "upload":
        upload.side_effect = TimeoutError(ACCOUNT + "private")
    if failure == "pin":
        monkeypatch.setenv(PREFIX + "CAP_SHA256", "0"*64)
    if failure == "account":
        p.ib.accounts = ["other"]
    result = client.post(PATH, json={}, headers=HEADERS)
    assert not main.STRATEGY_RUN_LOCK.locked() and not p.ib.writes
    assert ACCOUNT.encode() not in result.data and b"private" not in result.data
    assert verifier.call_args.kwargs == {"audience": AUDIENCE}
    assert verifier.call_args.args[0] == "synthetic"
    assert connect.call_args.kwargs["readonly"] is True
    p.ib.disconnect.assert_called_once()
    if failure:
        assert result.status_code == 503
        assert upload.call_count == int(failure == "upload")
        return
    assert result.status_code == 200 and result.json["status"] == "observed", result.json
    bucket.assert_called_once_with(B[5:-1])
    assert blob.call_args.args[0].startswith("reports/")
    upload.assert_called_once()
    assert upload.call_args.kwargs == dict(content_type="application/json", if_generation_match=0)
    assert json.loads(upload.call_args.args[0]) == result.json
    stream.check_cleanup()


@pytest.mark.parametrize("client_id", [0, -1, True, "1"])
@pytest.mark.parametrize("readonly", [True, False])
def test_pilot_rejects_invalid_client_before_transport(client_id, readonly):
    transport = Mock(side_effect=AssertionError)
    with pytest.raises(PilotWiringError, match="broker_client_id_invalid"):
        route.connect_broker(transport, host="synthetic", port=4002, client_id=client_id, timeout=2, readonly=readonly)
    transport.assert_not_called()


@pytest.mark.parametrize("client_id", [0, -1])
def test_observe_rejects_client_before_host_lookup(monkeypatch, authorized, client_id):
    main, client, _ = authorized
    monkeypatch.setattr(main, "IB_CLIENT_ID", client_id)
    host, preflight = Mock(), Mock()
    monkeypatch.setattr(main, "get_ib_host", host)
    monkeypatch.setattr(connection, "probe_tcp_endpoint", preflight)
    result = client.post(PATH, json={}, headers=HEADERS)
    assert result.status_code == 503
    host.assert_not_called()
    preflight.assert_not_called()
    assert not main.STRATEGY_RUN_LOCK.locked()


def _partial_login(monkeypatch, ib, sdk):
    # Keep QPK connect_ib, IB.connectAsync and Client request encoding.
    # Reply to every login request except reqAccountUpdatesMulti (76).
    def reply(message, version, *fields):
        if message == 61:
            sdk.wrapper.positionEnd()
        elif message == 6:
            sdk.wrapper.accountDownloadEnd(ACCOUNT)
        elif message == 7:
            sdk.wrapper.execDetailsEnd(fields[0])

    send = Mock(side_effect=reply)
    monkeypatch.setattr(connection, "probe_tcp_endpoint", Mock())
    monkeypatch.setattr(ib_insync, "IB", lambda: ib)
    monkeypatch.setattr(ib, "connect", sdk.connect, raising=False)
    monkeypatch.setattr(sdk.client, "connectAsync", AsyncMock())
    monkeypatch.setattr(sdk.client, "_apiReady", True)
    monkeypatch.setattr(sdk.client, "_accounts", [ACCOUNT])
    monkeypatch.setattr(sdk.client, "send", send)
    return send


@pytest.mark.parametrize("port", [4002, 7497])
def test_positive_login_no_binding_and_timeout_is_redacted(monkeypatch, authorized, inputs, capsys, caplog, port):
    caplog.set_level(logging.WARNING)
    main, client, _ = authorized
    p, stream, storage = inputs
    monkeypatch.setattr(main, "IB_PORT", port)
    monkeypatch.setattr(main, "IB_CLIENT_ID", 1)
    monkeypatch.setattr(main, "IB_CONNECT_TIMEOUT_SECONDS", 1)
    stream.client.port = port
    send = _partial_login(monkeypatch, p.ib, stream.sdk)
    logger = logging.getLogger("ib_insync.ib")
    # Simulate a fresh worker even though fixture setup already used connect_broker.
    monkeypatch.setattr(logger, "filters", [])
    monkeypatch.setattr(logger, "handlers", [logging.StreamHandler(sys.stderr)])
    result = client.post(PATH, json={}, headers=HEADERS)
    assert result.status_code == 200 and result.json["status"] == "observed"
    assert [call.args[0] for call in send.call_args_list] == [61, 6, 76, 7]
    assert not any(call.args == (15, 1, True) for call in send.call_args_list)
    stderr = capsys.readouterr().err
    timeout = "account updates for <account-id> request timed out"
    assert timeout in stderr and timeout in caplog.messages
    assert ACCOUNT not in stderr and ACCOUNT not in repr([vars(record) for record in caplog.records])
    upload = storage.return_value.bucket.return_value.blob.return_value.upload_from_string
    assert json.loads(upload.call_args.args[0]) == result.json
    assert ACCOUNT not in upload.call_args.args[0] and ACCOUNT.encode() not in result.data
    stream.check_cleanup()


def test_connection_filters_redact_formatted_arguments_and_exceptions(caplog):
    caplog.set_level(logging.WARNING)
    account = "F" + "2" * 7
    other = "U" + "3" * 7

    def connect(*args, **kwargs):
        logging.getLogger("ib_insync.wrapper").warning("account %s", account)
        try:
            raise ValueError(other)
        except ValueError:
            logging.getLogger(connection.__name__).exception("login %s", ACCOUNT)
        raise TimeoutError

    with pytest.raises(TimeoutError):
        route.connect_broker(connect, host="synthetic", port=4002, client_id=1, timeout=1, readonly=False)
    assert caplog.messages == ["account <account-id>", "login <account-id>"]
    assert "ValueError: <account-id>" in caplog.text
    for identifier in (ACCOUNT, account, other):
        assert identifier not in repr([vars(record) for record in caplog.records])


@pytest.mark.parametrize("key", [
    "FUSE_URI", "HALT_MARKER_URI", "BASELINE_STATE", "CAPITAL_STATE", "SIGNAL_STATE",
    "EXECUTION_MARKER", "LEASE_STATE", "APPROVAL_PREFIX", "STOP_OBJECT",
])
def test_overlapping_reports_return_refusal_without_upload(monkeypatch, authorized, key):
    _, client, _ = authorized
    monkeypatch.setenv(PREFIX + "OBSERVE_REPORTS", env()[PREFIX + key].rstrip("/") + "/reports/")
    upload = Mock()
    monkeypatch.setattr(route, "_publish", upload)
    result = client.post(PATH, json={}, headers=HEADERS)
    assert result.status_code == 503 and result.json["status"] == "blocked"
    assert result.json["reasons"] == ["namespace_overlap"]
    upload.assert_not_called()


@pytest.mark.parametrize("reports,matched,reason", [
    (REPORTS, False, "fuse_binding_mismatch"),
    (B + "protected-fuse/", False, "fuse_binding_mismatch"),
    (B + "protected-fuse/", True, "namespace_overlap"),
])
def test_fuse_binding_and_parent_prefix_never_publish_on_refusal(monkeypatch, authorized, inputs, reports, matched, reason):
    main, client, _ = authorized
    p, _, storage = inputs
    name = "pilot-execution-limits.v1"
    pinned = B + "protected-fuse/current.json"
    p.docs[name] = json.dumps(json.loads(p.docs[name]) | dict(fuse_source=pinned))
    monkeypatch.setenv(PREFIX + "LIMITS_SHA256", sha256(p.docs[name].encode()).hexdigest())
    monkeypatch.setenv(PREFIX + "OBSERVE_REPORTS", reports)
    if matched:
        monkeypatch.setenv(PREFIX + "FUSE_URI", pinned)
    monkeypatch.setattr(route, "connect_ib", Mock(return_value=p.ib))
    result = client.post(PATH, json={}, headers=HEADERS)
    assert result.status_code == 503 and result.json["status"] == "blocked"
    assert result.json["reasons"] == [reason]
    assert pinned.encode() not in result.data and ACCOUNT.encode() not in result.data
    storage.assert_not_called()
    assert p.ib.disconnect.call_count == int(not matched)
    assert not main.STRATEGY_RUN_LOCK.locked()


def test_mismatched_lease_returns_refusal_without_upload(monkeypatch, authorized):
    _, client, _ = authorized
    monkeypatch.setenv(PREFIX + "LEASE_STATE", B + "paper/wrong-lease")
    upload = Mock()
    monkeypatch.setattr(route, "_publish", upload)
    result = client.post(PATH, json={}, headers=HEADERS)
    assert result.status_code == 503 and result.json["status"] == "blocked"
    assert result.json["reasons"] == ["lease_binding_mismatch"]
    upload.assert_not_called()
