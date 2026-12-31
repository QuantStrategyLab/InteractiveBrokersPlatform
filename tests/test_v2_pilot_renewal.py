"""Same-step cap changes with synthetic approvals and real QPK storage transitions."""

from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
import json
from unittest.mock import Mock

import pytest
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard, _parse
from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError
from quant_platform_kit.risk.pilot_live_cap import _parse_state, parse_pilot_cap_record

from interactive_brokers_platform.application import v2_pilot_observe as preview
from interactive_brokers_platform.application.v2_pilot_baseline import REVIEW
from interactive_brokers_platform.application.v2_pilot_quotes import build_quote_reader
from interactive_brokers_platform.application.v2_pilot_run_lease import PilotStore
from interactive_brokers_platform.application.v2_pilot_wiring_config import PREFIX, load_deployment, PilotWiringError
from interactive_brokers_platform.entrypoints import v2_pilot_observe_route as observe
from tests.pilot_live_support import Harness
from tests.pilot_outcome_support import _unknown_submission
from tests.test_v2_pilot_config import CAP, LIMITS, NOW, config
from tests.test_v2_pilot_observe_route import CLAIMS, HEADERS, REPORTS, PATH as OBSERVE
from tests.test_v2_pilot_quotes import _attach_streams
from tests.test_v2_pilot_register_route import _capture_and_pin, service as service
from tests.test_v2_pilot_sell_after_loss_lock import _books, _lock
from tests.test_v2_pilot_wiring import env

CAP_NAME = "pilot-live-cap.v1"
LIMITS_NAME = "pilot-execution-limits.v1"


def successor(docs, *, signed=NOW, expires=NOW + timedelta(days=30), **changes):
    previous = docs[CAP_NAME]
    digest = parse_pilot_cap_record(previous).digest
    window = dict(signed_at=signed.isoformat(), valid_until=expires.isoformat())
    cap = json.dumps(json.loads(previous) | window | dict(replaces=digest))
    limits = json.loads(docs[LIMITS_NAME]) | window | changes
    limits["cap_record_digest"] = parse_pilot_cap_record(cap).digest
    archive = f"pilot-live-cap.v1.{digest}.json"
    docs.update({archive: previous, CAP_NAME: cap, LIMITS_NAME: json.dumps(limits)})
    return archive


def pin_successor(monkeypatch, service, **changes):
    docs = {name: text.decode() for name, text in service.docs.items()}
    archive = successor(docs, **changes)
    service.docs.update({name: text.encode() for name, text in docs.items()})
    for name, suffix in ((CAP_NAME, "CAP_SHA256"), (LIMITS_NAME, "LIMITS_SHA256")):
        monkeypatch.setenv(PREFIX + suffix, sha256(service.docs[name]).hexdigest())
    return archive


@pytest.mark.parametrize("kind", ["initial", "renewal", "reauthorization"])
@pytest.mark.parametrize("extra", [0, 1])
def test_validity_limit(kind, extra):
    window = dict(signed_at=NOW.isoformat(), valid_until=(NOW + timedelta(days=90, seconds=extra)).isoformat())
    record = json.loads(CAP) | window
    if kind != "initial":
        record["replaces"] = parse_pilot_cap_record(CAP).digest
    cap = json.dumps(record)
    data = LIMITS | window | dict(cap_record_digest=parse_pilot_cap_record(cap).digest)
    if kind == "reauthorization":
        data["approval_id"] = "approval-b"
    if extra:
        with pytest.raises(PilotLimitError, match="PILOT_APPROVAL_INVALID"):
            config(cap=cap, data=data, approval_id=data["approval_id"])
    else:
        assert config(cap=cap, data=data, approval_id=data["approval_id"]).limits.approval_id == data["approval_id"]


def test_window_policy_mismatch_refused():
    with pytest.raises(PilotWiringError, match="WINDOW_POLICY"):
        load_deployment(env(WINDOW_POLICY="xnys-close-minus-10m-v1"))


@pytest.mark.parametrize("sources", [["other"], ["feed", "other"]])
def test_source_must_match_the_adapter_even_if_approved(sources):
    with pytest.raises(PilotLimitError, match="PILOT_APPROVAL_INVALID"):
        config(data=LIMITS | dict(allowed_quote_sources=sources))
    limits = replace(config().limits, allowed_quote_sources=frozenset(sources))
    with pytest.raises(PilotLimitError, match="PILOT_APPROVAL_INVALID"):
        with build_quote_reader(Mock(), limits=limits, source=sources[0]):
            pytest.fail("unimplemented feed")


def test_cycle_renews_under_lease_once_then_runs_normal_checks(monkeypatch):
    pilot = Harness(monkeypatch)
    pilot.initialize()
    archive = successor(pilot.docs)
    transition = PilotReservationGuard.renew_cap
    calls = []

    def renew(guard, *, predecessor_json):
        assert json.loads(pilot.objects[pilot.runtime.lease_state])["state"] == "held"
        guard.session.require_writer_authority()
        calls.append(predecessor_json)
        return transition(guard, predecessor_json=predecessor_json)

    monkeypatch.setattr(PilotReservationGuard, "renew_cap", renew)
    assert pilot.run().status == "completed"
    assert len(pilot.ib.writes) == 1
    assert _parse_state(pilot.risk.read_state().guard).digest == parse_pilot_cap_record(pilot.docs[CAP_NAME]).digest
    assert calls == [pilot.docs.pop(archive)]
    pilot.run()
    assert len(calls) == 1 and len(pilot.ib.writes) == 1


@pytest.mark.parametrize("fault", ["missing", "mismatch", "fork", "terms", "new_id"])
def test_renewal_refuses_before_order_or_reservation(monkeypatch, fault):
    pilot = Harness(monkeypatch)
    pilot.initialize()
    before = pilot.risk.read_state()
    archive = successor(pilot.docs)
    if fault == "missing":
        del pilot.docs[archive]
    elif fault == "mismatch":
        pilot.docs[archive] = pilot.docs[CAP_NAME]
    elif fault == "fork":
        successor(pilot.docs, signed=NOW - timedelta(seconds=1))
    elif fault == "terms":
        pilot.docs[LIMITS_NAME] = json.dumps(json.loads(pilot.docs[LIMITS_NAME]) | dict(max_daily_loss_usd="19"))
    else:
        pilot.runtime = replace(pilot.runtime, approval_id="approval-b")
        pilot.docs[LIMITS_NAME] = json.dumps(json.loads(pilot.docs[LIMITS_NAME]) | dict(approval_id="approval-b"))
    receipt = pilot.run()
    assert receipt.status == "blocked" and receipt.reasons == (REVIEW,)
    assert pilot.risk.read_state() == before and not pilot.ib.writes


def test_renewal_preserves_cumulative_and_daily_locks(monkeypatch):
    pilot = Harness(monkeypatch)
    pilot.initialize()
    _lock(pilot, "cumulative")
    pilot.run()
    prior = pilot.risk.read_state()
    assert prior.max_loss_latched_at and prior.daily_latched_at
    _books(pilot, 1000, 0)
    pilot.ib.values["RealizedPnL"].value = "0"
    successor(pilot.docs)
    assert pilot.run().status == "blocked"
    after = pilot.risk.read_state()
    assert _parse_state(after.guard).digest == parse_pilot_cap_record(pilot.docs[CAP_NAME]).digest
    assert after.max_loss_latched_at == prior.max_loss_latched_at
    assert after.daily_latched_at == prior.daily_latched_at and not pilot.ib.writes


@pytest.mark.parametrize("service", ["live"], indirect=True)
def test_registered_live_renewal_does_not_initialize_again(monkeypatch, service):
    _capture_and_pin(monkeypatch, service)
    assert service.post().json["status"] == "completed"
    store = PilotStore(service.deployment.namespace.capital_state)
    before = _parse(store.load()[0])
    pin_successor(monkeypatch, service)
    assert service.post().json["status"] == "completed"
    text, version = store.load()
    after = _parse(text)
    assert version == 2 and after.guard != before.guard and replace(after, guard=before.guard) == before
    assert service.connect.call_args.kwargs["readonly"] and not service.pilot.ib.writes
    assert service.post().status_code == 409 and store.load()[1] == version


@pytest.mark.parametrize("missing", [False, True])
def test_observe_applies_only_pending_renewal(monkeypatch, service, missing):
    monkeypatch.setenv(PREFIX + "OBSERVE_ENABLED", "true")
    monkeypatch.setenv(PREFIX + "OBSERVE_REPORTS", REPORTS)
    observe.register_observe_route(service.main)
    _capture_and_pin(monkeypatch, service)
    assert service.post().json["status"] == "completed"
    archive = pin_successor(monkeypatch, service)
    if missing:
        del service.docs[archive]
    pilot = service.pilot
    stream = _attach_streams(pilot)
    stream.client.port = service.main.IB_PORT
    monkeypatch.setattr(service.main, "IB_CONNECT_TIMEOUT_SECONDS", 2)
    monkeypatch.setattr(observe, "connect_ib", service.connect)
    monkeypatch.setattr(observe, "read_gcs_object", service.reader)
    monkeypatch.setattr(observe, "_utc_now", lambda: NOW)
    monkeypatch.setattr(preview, "flex_readers", lambda *_: (pilot.runtime.read_flex, pilot.ib.confirmations))
    build = observe.build_observe_runtime
    monkeypatch.setattr(observe, "build_observe_runtime", lambda wiring, **kw: build(
        wiring, monotonic=pilot.runtime.monotonic, **kw))
    service.verifier.return_value = CLAIMS
    response = service.client.post(OBSERVE, headers=HEADERS, json={})
    assert response.status_code == 200
    store = PilotStore(service.deployment.namespace.capital_state)
    text, version = store.load()
    if missing:
        assert response.json["reasons"] == [REVIEW] and version == 1
    else:
        # The renewed single-symbol book cannot price the pending initial portfolio.
        assert response.json["status"] == "blocked" and "INVALID_PRICE_SHY" in response.json["reasons"]
        assert response.json["plan"]["rebalance"] and not response.json["plan"]["orders"]
        assert _parse_state(_parse(text).guard).digest == parse_pilot_cap_record(service.docs[CAP_NAME].decode()).digest
        assert version == 2
    assert not pilot.ib.writes and not pilot.ib.cancels


def test_uncertain_renewal_keeps_lease_and_stops_before_submission(monkeypatch):
    pilot = Harness(monkeypatch)
    pilot.initialize()
    successor(pilot.docs)
    write = GcsPilotCapStateStore.compare_and_set

    def lost_ack(store, document, version):
        assert write(store, document, version)
        raise TimeoutError()

    monkeypatch.setattr(GcsPilotCapStateStore, "compare_and_set", lost_ack)
    assert pilot.run().reasons == (REVIEW,)
    assert json.loads(pilot.objects[pilot.runtime.lease_state])["state"] == "held"
    assert _parse_state(pilot.risk.read_state().guard).digest == parse_pilot_cap_record(pilot.docs[CAP_NAME]).digest
    assert not pilot.ib.writes and not pilot.risk.read_state().pending


def test_unknown_order_after_renewal_still_requires_reconciliation(monkeypatch):
    pilot = Harness(monkeypatch, smoke_complete=True)
    pilot.initialize()
    successor(pilot.docs)
    item = _unknown_submission(pilot, "timeout")
    assert pilot.run().status == "blocked"
    assert len(pilot.ib.writes) == 1 and pilot.risk.read_state().pending == (item,)


@pytest.mark.parametrize("mode", ["paper", "live"])
def test_successor_pin_mounts_register_route_without_switch(strategy_module_factory, mode):
    from tests.test_v2_pilot_register_route import FLAG, PATH, _settings_for

    settings = _settings_for(mode) | {FLAG: None, PREFIX + "SUCCESSOR_SHA256": "a" * 64}
    main = strategy_module_factory(**settings)
    assert PATH in {rule.rule for rule in main.app.url_map.iter_rules()}


@pytest.mark.parametrize("service", ["paper", "live"], indirect=True)
@pytest.mark.parametrize("enabled", [True, False])
def test_pending_renewal_outside_session_is_ops_only(monkeypatch, service, enabled):
    from interactive_brokers_platform.entrypoints import v2_pilot_register_route as route
    from tests.test_v2_pilot_register_route import FLAG, OPS_CLAIMS

    _capture_and_pin(monkeypatch, service)
    assert service.post().json["status"] == "completed"
    pin_successor(monkeypatch, service)
    monkeypatch.setenv(PREFIX + "SUCCESSOR_SHA256", "a" * 64)
    if not enabled:
        monkeypatch.delenv(FLAG)
    monkeypatch.setattr(route, "_utc_now", lambda: NOW.replace(hour=22))
    calendar = Mock(side_effect=AssertionError)
    monkeypatch.setattr(route, "resolve_market_session", calendar)
    service.connect.reset_mock()
    service.verifier.return_value = CLAIMS
    assert service.post().status_code == 403
    service.verifier.return_value = OPS_CLAIMS
    result = service.post()
    assert result.status_code == 200 and result.json["status"] == "completed"
    assert service.post().status_code == 409
    calendar.assert_not_called()
    service.connect.assert_called_once()
    assert service.connect.call_args.kwargs["readonly"] and not service.pilot.ib.writes


@pytest.mark.parametrize("pinned", [False, True])
def test_successor_alone_cannot_capture_or_initialize(monkeypatch, service, pinned):
    from tests.test_v2_pilot_register_route import FLAG

    if pinned:
        _capture_and_pin(monkeypatch, service)
    monkeypatch.delenv(FLAG)
    monkeypatch.setenv(PREFIX + "SUCCESSOR_SHA256", "a" * 64)
    service.connect.reset_mock()
    result = service.post()
    assert result.status_code == 409 and result.json == {"error": "already_registered"}
    service.connect.assert_not_called()
    assert not service.bucket.documents


def test_successor_renewal_requires_receipts_before_any_write(monkeypatch, service):
    from tests.test_v2_pilot_register_route import FLAG

    _capture_and_pin(monkeypatch, service)
    assert service.post().json["status"] == "completed"
    pin_successor(monkeypatch, service)
    monkeypatch.delenv(FLAG)
    monkeypatch.setenv(PREFIX + "SUCCESSOR_SHA256", "a" * 64)
    monkeypatch.delenv(PREFIX + "RECEIPTS")
    service.connect.reset_mock()
    before = dict(service.bucket.generations)
    assert service.post().status_code == 503
    service.connect.assert_not_called()
    assert service.bucket.generations == before
