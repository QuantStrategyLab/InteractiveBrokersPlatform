"""Synthetic status readers with isolated books, guard, journal and snapshot publication."""

from dataclasses import replace
from datetime import datetime, timedelta
from email.message import Message
from io import BytesIO
import json
from threading import Lock
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError

from flask import Flask
import pytest
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common._account_run_lease import AccountRunLease
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard, _parse
from quant_platform_kit.risk.pilot_live_cap import _parse_state

from interactive_brokers_platform.application import v2_pilot_ops_status as ops
from interactive_brokers_platform.application import v2_pilot_route_auth as auth
from interactive_brokers_platform.application.v2_pilot_wiring_config import PREFIX, PilotWiringError, load_deployment
from interactive_brokers_platform.entrypoints import v2_pilot_status_route as route
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests.pilot_live_support import Harness
from tests.pilot_outcome_support import _broker_book, _unknown_submission
from tests.test_v2_pilot_config import NOW
from tests.test_v2_pilot_execute_route import _settings
from tests.test_v2_pilot_observe_route import CLAIMS, HEADERS
from tests.test_v2_pilot_register_route import OPS_CLAIMS
from tests.test_v2_pilot_wiring import B, DOCS, env

PATH = "/v2-pilot-status"
FLAG = PREFIX + "STATUS_ENABLED"
STATUS_CLAIMS = CLAIMS | {"sub": "reader"}
LATER = NOW + timedelta(days=10)
RISK = ("daily_locked", "cumulative_locked", "review_required", "unknown_attempts", "unresolved_attempts")


@pytest.mark.parametrize("mode", ["paper", "live"])
def test_disjoint_route_matrix(strategy_module_factory, monkeypatch, mode):
    settings = _settings(mode) | {PREFIX + key + "_ENABLED": "true" for key in ("REGISTER", "REAUTHORIZE", "STATUS")}
    if mode == "paper":
        settings[PREFIX + "OBSERVE_ENABLED"] = "true"
    settings[PREFIX + "CALLER_SUBJECTS"] = "first,scheduler"
    settings[PREFIX + "OPS_SUBJECTS"] = "second,ops"
    settings[PREFIX + "STATUS_SUBJECTS"] = "third,reader"
    main = strategy_module_factory(**settings)
    client = main.app.test_client()
    verify = Mock()
    monkeypatch.setattr(auth.id_token, "verify_oauth2_token", verify)
    scheduler = [mode, "fuse"] + (["observe"] if mode == "paper" else [])
    operations = ["register", "reauthorize"]
    for claims, forbidden in (
        (CLAIMS, operations + ["status"]),
        (OPS_CLAIMS, scheduler + ["status"]),
        (STATUS_CLAIMS, scheduler + operations),
    ):
        verify.return_value = claims
        for name in forbidden:
            response = client.post("/v2-pilot-" + name, headers=HEADERS, json={})
            assert response.status_code == 403, (claims["sub"], name)
    verify.return_value = STATUS_CLAIMS
    with main.STRATEGY_RUN_LOCK:
        assert client.post(PATH, headers=HEADERS, json={}).status_code == 409


@pytest.mark.parametrize("op", ["STATUS", "REGISTER", "REAUTHORIZE"])
@pytest.mark.parametrize("setting", ["OPS_SUBJECTS", "CALLER_SUBJECTS"])
@pytest.mark.parametrize("bad", [None, "", " ", "a,,b", "a, b", "a,"])
def test_strict_subject_lists(op, setting, bad):
    values = dict(OPS_SUBJECTS="ops", CALLER_SUBJECTS="scheduler", STATUS_SUBJECTS="reader")
    values[setting] = bad
    with pytest.raises(PilotWiringError, match=f"(missing|blank|malformed):{PREFIX}{setting}"):
        load_deployment(env(**values, **{op + "_ENABLED": "true"}, REGISTRATION_SHA256="c" * 64,
                            REAUTHORIZATION_SHA256="b" * 64, RECEIPTS=B + "out/"))


@pytest.mark.parametrize("mode", ["paper", "live"])
@pytest.mark.parametrize("bad", [None, "", " ", "a,,b", "a, b", "a,", "a,*"])
def test_status_requires_valid_readers_at_startup(strategy_module_factory, mode, bad):
    settings = _settings(mode) | {FLAG: "true", PREFIX + "STATUS_SUBJECTS": bad}
    with pytest.raises(PilotWiringError, match=f"(missing|blank|malformed):{PREFIX}STATUS_SUBJECTS"):
        strategy_module_factory(**settings)


@pytest.mark.parametrize("left,right", [
    ("CALLER_SUBJECTS", "OPS_SUBJECTS"),
    ("CALLER_SUBJECTS", "STATUS_SUBJECTS"),
    ("OPS_SUBJECTS", "STATUS_SUBJECTS"),
])
def test_overlap_refused_even_with_ops_and_status_disabled(strategy_module_factory, left, right):
    values = {left: "a,shared", right: "shared,b"}
    with pytest.raises(PilotWiringError, match="caller_subjects_overlap"):
        load_deployment(env(**values))
    settings = _settings("paper") | {PREFIX + key: value for key, value in values.items()}
    with pytest.raises(PilotWiringError, match="caller_subjects_overlap"):
        strategy_module_factory(**settings)


def test_receipts_required_in_status_only_service():
    with pytest.raises(PilotWiringError, match="missing:IBKR_V2_PILOT_RECEIPTS"):
        load_deployment(env(STATUS_ENABLED="true", STATUS_SUBJECTS="reader",
                            OPS_SUBJECTS="ops", CALLER_SUBJECTS="scheduler"))


def _receipt(mode, digit, at):
    call = digit * 32
    blob = Mock()
    blob.name = f"protected/receipts/calls/{at.date()}/{call}.json"
    blob.download_as_bytes.return_value = json.dumps(dict(
        schema_version="pilot-call-receipt.v1", service="pilot-" + mode, call_id=call,
        received_at=at.isoformat(), cycle_receipt_key="private",
    )).encode()
    return blob


def _service(monkeypatch, pilot):
    mode, ns = pilot.ns.gateway_session, pilot.ns
    settings = _settings(mode) | {
        FLAG: "true", PREFIX + "STATUS_SUBJECTS": "reader", PREFIX + mode.upper() + "_ENABLED": "false",
    }
    for key in ("APPROVAL_PREFIX", "FUSE_URI", "HALT_MARKER_URI", "RECEIPTS", "STOP_OBJECT"):
        settings[PREFIX + key] = settings[PREFIX + key].replace(B + mode + "/", B + "protected/")
    for key in ("account_id", "execution_marker", "capital_state", "baseline_state", "signal_state"):
        settings[PREFIX + key.upper()] = getattr(ns, key)
    settings[PREFIX + "LEASE_STATE"] = pilot.runtime.lease_state
    settings[PREFIX + "TARGET_ID"] = pilot.target
    for name, value in (settings | (pilot.runtime.control_env or {})).items():
        if value is not None:
            monkeypatch.setenv(name, value)
    d = load_deployment()
    target = SimpleNamespace(execution_environment=mode, strategy_release=True)
    main = SimpleNamespace(
        SERVICE_NAME=d.service_name, ACCOUNT_IDS=[ns.account_id], app=Flask(__name__),
        RUNTIME_SETTINGS=SimpleNamespace(ib_gateway_mode=mode, runtime_target=target),
        STRATEGY_RUN_LOCK=Lock(), IB_PORT=4002 if mode == "paper" else 4001,
        IB_CLIENT_ID=1, IB_CONNECT_TIMEOUT_SECONDS=4, get_ib_host=lambda: "synthetic",
    )
    route.register_status_route(main)
    ib = pilot.ib
    ib.client = SimpleNamespace(port=main.IB_PORT, clientId=1)
    ib.disconnect = Mock()
    connect = Mock(return_value=ib)
    monkeypatch.setattr(ops, "connect_ib", connect)
    monkeypatch.setattr(auth.id_token, "verify_oauth2_token", Mock(return_value=STATUS_CLAIMS))
    monkeypatch.setattr(ops, "_utc_now", lambda: LATER)
    monkeypatch.setattr(route, "_utc_now", lambda: LATER)
    read = Mock(return_value=DOCS["pilot-live-cap.v1"])
    monkeypatch.setattr(ops, "read_gcs_object", read)
    storage = Mock()
    monkeypatch.setattr(auth.storage, "Client", lambda: storage)
    storage.list_blobs.return_value = [_receipt(mode, "f", NOW), _receipt(mode, "1", NOW + timedelta(seconds=1))]
    objects = {
        ns.capital_state: (pilot.risk._store.load()[0], 9), d.lease_state: (None, 0),
        d.namespace.stop_object: (json.dumps(dict(schema_version="pilot-paper-permit.v1",
                                                 enabled=False, stop_revision=5)), 11),
    }
    monkeypatch.setattr(ops, "GcsPilotCapStateStore", lambda uri: SimpleNamespace(load=lambda: objects[uri]))
    blocked = Mock(side_effect=AssertionError("status write"))
    for owner, method in ((ib, "placeOrder"), (ib, "cancelOrder"), (GcsPilotCapStateStore, "compare_and_set"),
                          (PilotReservationGuard, "reserve_order"), (AccountRunLease, "acquire"),
                          (AccountRunLease, "release"), (pilot.objects, "create_text"),
                          (pilot.objects, "write_text_if_version")):
        monkeypatch.setattr(owner, method, blocked)
    client = main.app.test_client()
    blob = storage.bucket.return_value.blob
    return SimpleNamespace(main=main, ib=ib, d=d, connect=connect, read=read, objects=objects, storage=storage,
                           client=client, post=lambda: client.post(PATH, headers=HEADERS, json={}), blob=blob,
                           upload=blob.return_value.upload_from_string, blocked=blocked, pilot=pilot)


@pytest.fixture
def service(monkeypatch, request):
    pilot = Harness(monkeypatch, paper=getattr(request, "param", "paper") == "paper")
    pilot.initialize()
    result = _service(monkeypatch, pilot)
    yield result
    result.blocked.assert_not_called()


def test_request_contract(service, monkeypatch):
    client = service.client
    assert client.get(PATH).status_code == 405
    assert client.post(PATH, json={}).status_code == 403
    for body in ({"publish": False}, {"mode": "live"}, [], None):
        assert client.post(PATH, headers=HEADERS, json=body).status_code == 400
    assert client.post(PATH + "?mode=paper", headers=HEADERS, json={}).status_code == 400
    with service.main.STRATEGY_RUN_LOCK:
        assert service.post().status_code == 409
    monkeypatch.setenv(FLAG, "True")
    assert service.post().status_code == 404
    monkeypatch.setenv(FLAG, "true")
    service.main.ACCOUNT_IDS = []
    assert service.post().status_code == 503
    service.connect.assert_not_called()
    service.upload.assert_not_called()


@pytest.mark.parametrize("service", ["paper", "live"], indirect=True)
def test_read_then_publish_exact_snapshot(service):
    s = service
    s.pilot.fuse["readback"]["blocks_orders"] = True
    s.ib.now = LATER

    def publish(*args, **kwargs):
        assert not s.main.STRATEGY_RUN_LOCK.locked()
        s.ib.disconnect.assert_called_once()
        s.storage.list_blobs.assert_called_once()

    s.upload.side_effect = publish
    response = s.post()
    assert response.status_code == 200
    snapshot = response.json
    fields = snapshot["fields"]
    assert snapshot["environment"] == s.d.mode
    assert snapshot["trade_date"] == LATER.date().isoformat()
    assert all(datetime.fromisoformat(f["sampled_at"]) == LATER for f in fields.values())
    assert all(f["reason"] is None for f in fields.values()), fields
    values = {k: f["value"] for k, f in fields.items()}
    assert [values[k] for k in ("working_orders", "pilot_working_orders", "pending_reservations")] == [0, 0, 0]
    assert [values[k] for k in RISK] == [False, False, False, 0, 0]
    assert values["lease"] == {"state": "free"}
    assert values["approval_digests"] == dict(s.d.document_digests)
    assert datetime.fromisoformat(values["valid_until"]) < LATER
    assert values["latest_call"]["key"] == f"calls/{NOW.date()}/{'1' * 32}.json"
    assert values["latest_call"]["received_at"] == (NOW + timedelta(seconds=1)).isoformat()
    if s.d.mode == "paper":
        assert values["stop"] == dict(enabled=False, stop_revision=5, generation=11)
    else:
        assert values["stop"] == dict(halted=False, stop_revision=s.pilot.control["stop_revision"])
    s.read.assert_called_once_with(s.d.approval_prefix + "pilot-live-cap.v1")
    assert s.connect.call_args.kwargs["readonly"] is True
    s.blob.assert_called_once_with(f"protected/receipts/status/{LATER.date()}/{snapshot['snapshot_id']}.json")
    s.upload.assert_called_once_with(response.get_data(as_text=True), content_type="application/json",
                                     if_generation_match=0, retry=None)
    for private in (s.d.namespace.account_id, s.d.binding.account_key, "private", "gs://"):
        assert private.encode() not in response.data


def test_publish_failure_is_not_success(service):
    service.upload.side_effect = TimeoutError("private")
    result = service.post()
    assert result.status_code == 500 and result.json == {"error": "status_publish_failed"}
    service.upload.assert_called_once()
    assert not service.main.STRATEGY_RUN_LOCK.locked()


@pytest.mark.parametrize("paper", [True, False], ids=["paper", "live"])
def test_interrupted_ack_keeps_pilot_count_unknown(monkeypatch, paper):
    pilot = Harness(monkeypatch, paper=paper)
    pilot.initialize()
    create = pilot.objects.create_text

    def interrupt_ack(uri, data, content_type):
        if uri.endswith("/pilot_ack.json"):
            raise SystemExit("interrupted before ACK persistence")
        return create(uri, data, content_type)

    monkeypatch.setattr(pilot.objects, "create_text", interrupt_ack)
    with pytest.raises(SystemExit, match="before ACK"):
        if paper:
            run_pilot_rehearsal(signal_date=NOW.date(), runtime=pilot.runtime)
        else:
            pilot.run()
    [attempt] = pilot.risk.session.read_state()["attempts"].values()
    assert attempt["certainty"] == "PREPARED" and attempt["observation"] is None
    [(_, order)] = pilot.ib.writes
    assert order.orderRef == attempt["attempt_id"]
    order.permId = 21
    pilot.ib.active = [SimpleNamespace(order=order)]
    s = _service(monkeypatch, pilot)
    now = NOW
    monkeypatch.setattr(ops, "_utc_now", lambda: now)
    monkeypatch.setattr(route, "_utc_now", lambda: now)
    assert ops.order_key_reader(s.d, pilot.ib, ops._utc_now)() == {}
    response = s.post()
    assert response.status_code == 200
    fields = response.json["fields"]
    assert fields["working_orders"]["value"] == 1
    assert fields["pilot_working_orders"] == dict(
        value=None, reason="PILOT_ATTEMPT_UNRESOLVED", sampled_at=NOW.isoformat(),
    )
    assert s.upload.call_args.args[0] == response.get_data(as_text=True)

    # An empty book after UTC midnight is still on the same ET trading day.
    pilot.ib.active = []
    now = NOW + timedelta(hours=10)
    fields = s.post().json["fields"]
    assert fields["working_orders"]["value"] == 0
    assert fields["pilot_working_orders"] == dict(
        value=None, reason="PILOT_ATTEMPT_UNRESOLVED", sampled_at=now.isoformat(),
    )
    now = NOW + timedelta(days=1)
    assert s.post().json["fields"]["pilot_working_orders"] == dict(value=0, reason=None, sampled_at=now.isoformat())
    s.blocked.assert_not_called()


def test_order_counts_sampled_after_connect_and_identity(monkeypatch, service):
    now = NOW

    def connect(*args, **kwargs):
        nonlocal now
        now += timedelta(seconds=40)
        return service.ib

    def accounts():
        nonlocal now
        now += timedelta(seconds=1)
        return service.ib.accounts

    def book():
        nonlocal now
        now += timedelta(seconds=2)
        return []

    monkeypatch.setattr(ops, "_utc_now", lambda: now)
    monkeypatch.setattr(route, "_utc_now", lambda: now)
    service.connect.side_effect = connect
    monkeypatch.setattr(service.ib, "managedAccounts", accounts)
    monkeypatch.setattr(service.ib, "reqAllOpenOrders", book)
    fields = service.post().json["fields"]
    for name in ("working_orders", "pilot_working_orders"):
        assert fields[name] == dict(value=0, reason=None, sampled_at=(NOW + timedelta(seconds=41)).isoformat())


def test_held_lease_and_unknown_with_two_working_orders(monkeypatch):
    pilot = Harness(monkeypatch, smoke_complete=True)
    pilot.initialize()
    _unknown_submission(pilot, "timeout")
    _broker_book(pilot, 0)
    pilot.ib.cached = [*pilot.ib.active, SimpleNamespace(order=SimpleNamespace(
        account=pilot.ns.account_id, permId=22, clientId=2, orderId=7, orderRef="",
    ))]
    s = _service(monkeypatch, pilot)
    state = _parse(s.objects[s.d.namespace.capital_state][0])
    guard = replace(_parse_state(state.guard), latched_at=NOW)
    locked = replace(state, guard=guard.dump(), daily_latched_at=NOW, daily_latched_on=NOW.date())
    s.objects[pilot.ns.capital_state] = (locked._dump(), 10)
    run_id = "a" * 32
    held = dict(account=state.account_root, state="held", run_id=run_id, purpose="execute",
                acquired_at=NOW.isoformat(), holder=dict(service="private", instance="private", revision="private"))
    s.objects[s.d.lease_state] = (json.dumps(held), 12)
    before = dict(pilot.objects)
    response = s.post()
    assert response.status_code == 200
    values = {k: f["value"] for k, f in response.json["fields"].items()}
    assert values["lease"] == dict(state="held", holder_generation=12)
    assert [values[k] for k in ("working_orders", "pilot_working_orders", "pending_reservations")] == [2, 1, 1]
    assert [values[k] for k in RISK] == [True, True, True, 1, 1]
    assert pilot.objects == before
    s.blocked.assert_not_called()
    for private in (pilot.ns.account_id, state.account_root, "private", run_id):
        assert private.encode() not in response.data


def _fail(monkeypatch, s, source):
    failure = OSError("private")
    if source == "broker":
        s.connect.side_effect = failure
    elif source == "identity":
        s.ib.accounts = ["private"]
    elif source == "book":
        s.ib.reqAllOpenOrders = lambda: None
    elif source == "keys":
        monkeypatch.setattr(ops, "order_key_reader", Mock(side_effect=failure))
    elif source == "guard":
        s.objects[s.d.namespace.capital_state] = (None, 0)
    elif source == "journal":
        monkeypatch.setattr(s.pilot.objects, "list", Mock(side_effect=failure))
    elif source == "lease":
        s.objects[s.d.lease_state] = ("private", 4)
    elif source == "stop":
        s.objects[s.d.namespace.stop_object] = ("private", 1)
    elif source == "approval":
        s.read.side_effect = failure
    elif source == "list":
        s.storage.list_blobs.side_effect = failure
    elif source == "receipt":
        s.storage.list_blobs.return_value[0].download_as_bytes.side_effect = failure
    else:
        s.storage.list_blobs.return_value = []


@pytest.mark.parametrize("source,missing", [
    ("broker", ("working_orders", "pilot_working_orders")),
    ("identity", ("working_orders", "pilot_working_orders")),
    ("book", ("working_orders", "pilot_working_orders")),
    ("keys", ("pilot_working_orders",)),
    ("guard", ("pending_reservations", "guard_generation", *RISK)),
    ("journal", ("journal_head", "pilot_working_orders", *RISK)),
    ("lease", ("lease",)), ("stop", ("stop",)), ("approval", ("valid_until",)),
    ("list", ("latest_call",)), ("receipt", ("latest_call",)), ("empty", ("latest_call",)),
])
def test_failed_sources_are_local_and_redacted(monkeypatch, service, source, missing):
    s = service
    _fail(monkeypatch, s, source)
    response = s.post()
    assert response.status_code == 200 and b"private" not in response.data
    fields = response.json["fields"]
    assert {name for name, sample in fields.items() if sample["value"] is None} == set(missing)
    for name, field in fields.items():
        assert datetime.fromisoformat(field["sampled_at"]) == LATER
        if name in missing:
            assert field["reason"].endswith("_UNAVAILABLE")
        else:
            assert field["reason"] is None


@pytest.mark.parametrize("service", ["live"], indirect=True)
@pytest.mark.parametrize("stopped", [True, False])
def test_live_stop_readback(monkeypatch, service, stopped):
    def read(req, timeout):
        if not stopped:
            raise TimeoutError("private")
        data = json.dumps(dict(ok=False, error="pilot_stop_active", halted=True, stop_revision=42)).encode()
        raise HTTPError(req.full_url, 409, "private", Message(), BytesIO(data))

    monkeypatch.setattr(service.pilot, "open", read)
    result = service.post()
    assert result.status_code == 200 and b"private" not in result.data
    fields = result.json["fields"]
    if stopped:
        assert fields["stop"]["value"] == dict(halted=True, stop_revision=42)
    else:
        assert fields["stop"]["value"] is None and fields["stop"]["reason"] == "STOP_UNAVAILABLE"
    assert fields["working_orders"]["value"] == 0


def test_distinct_samples_and_latest_call_across_prefixes(monkeypatch, service):
    instants = iter(LATER + timedelta(seconds=n) for n in range(20))
    monkeypatch.setattr(ops, "_utc_now", lambda: next(instants))
    monkeypatch.setenv(PREFIX + "OBSERVE_REPORTS", B + "reports/")
    later = _receipt("paper", "0", LATER)
    later.name = later.name.replace("protected/receipts/", "reports/")
    older = service.storage.list_blobs.return_value
    service.storage.list_blobs.side_effect = [older, [later]]
    fields = service.post().json["fields"]
    assert fields["working_orders"]["sampled_at"] < fields["lease"]["sampled_at"] < fields["stop"]["sampled_at"]
    assert fields["latest_call"]["value"]["prefix"] == "observe_reports"
    for previous in older:
        previous.download_as_bytes.assert_not_called()


def test_journal_only_stop_uses_the_guard_baseline(service):
    state = _parse(service.objects[service.d.namespace.capital_state][0])
    journal = service.pilot.risk.session.read_state()
    sequence = journal["generation"] + 1
    basis = dict(start=state.day_start_nav_usd, first_day=state.first_day, day_flow=0, pilot_flow=0, nav=930, pnl=-70)
    journal.update(generation=sequence, pilot_stop_evidence={sequence: (True, basis)},
                   pilot_stops=[(sequence, NOW, state.trade_date, False, False, None)])
    flags = ops._risk(state, journal)
    assert flags["daily_locked"] and flags["cumulative_locked"] and flags["review_required"]
    assert not state.daily_latched_at and not state.max_loss_latched_at
    cleared = ops._risk(replace(state, stop_sequence=sequence), journal)
    assert not any(cleared.values())
