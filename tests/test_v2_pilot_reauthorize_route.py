"""Owner-only pilot re-authorization with synthetic Gateway and account storage."""

from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
import json
from unittest.mock import Mock

import pytest
from ib_insync import Position, Stock
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard, _parse
from quant_platform_kit.common.runtime_control_client import PilotControlRejected
from quant_platform_kit.risk.pilot_live_cap import _parse_state, parse_pilot_cap_record

from interactive_brokers_platform.application import v2_pilot_day_roll as roll
from interactive_brokers_platform.application import v2_pilot_live_factory as factory
from interactive_brokers_platform.application import v2_pilot_status as status
from interactive_brokers_platform.application.v2_pilot_baseline import load
from interactive_brokers_platform.application.v2_pilot_run_lease import PilotStore, _manager
from interactive_brokers_platform.application.v2_pilot_wiring_config import PREFIX, REAUTHORIZATION
from interactive_brokers_platform.entrypoints import v2_pilot_reauthorize_route as route
from interactive_brokers_platform.entrypoints import v2_pilot_register_route as registration
from interactive_brokers_platform.entrypoints.v2_pilot_live import run_pilot_live
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests.test_v2_pilot_config import NOW
from tests.test_v2_pilot_day_roll import _next, _report
from tests.test_v2_pilot_execute_route import _settings
from tests.test_v2_pilot_live_working_settlement import _count_reserves
from tests.test_v2_pilot_observe_route import CLAIMS, HEADERS, check_call
from tests.test_v2_pilot_register_route import OPS_CLAIMS, _capture_and_pin, service as service
from tests.test_v2_pilot_renewal import CAP_NAME, LIMITS_NAME, pin_successor

PATH = "/v2-pilot-reauthorize"
FLAG = PREFIX + "REAUTHORIZE_ENABLED"
PIN = PREFIX + "REAUTHORIZATION_SHA256"
AFTER = NOW + timedelta(seconds=1)
LATCH = NOW.replace(hour=20, minute=55)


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


def _stop(monkeypatch, service):
    if service.deployment.mode == "paper":
        monkeypatch.setattr(status, "_STOPS", {})
        service.permit = PilotStore(service.deployment.namespace.stop_object)
        text = json.dumps(dict(schema_version="pilot-paper-permit.v1", enabled=False, stop_revision=1))
        assert service.permit.compare_and_set(text, 0)
    else:
        service.control = Mock(side_effect=PilotControlRejected("PILOT_STOP_ACTIVE"))
        monkeypatch.setattr(factory, "require_pilot_runtime_control", service.control)


@pytest.fixture
def locked(request, monkeypatch, service):
    post = _enable(monkeypatch, service)
    monkeypatch.setenv(FLAG, "false")
    latched, shares, daily = getattr(request, "param", (NOW, 0, True))
    if shares:
        ib = service.pilot.ib
        ib.positions = [Position(service.pilot.ns.account_id, Stock("QLD", "SMART", "USD"), shares, 50)]
        for tag in ("TotalCashValue", "SettledCash"):
            ib.values[tag].value = str(1000 - 50 * shares)
    _capture_and_pin(monkeypatch, service)
    assert service.post().json["status"] == "completed"
    service.blob.reset_mock()
    store = PilotStore(service.deployment.namespace.capital_state)
    raw, version = store.load()
    initial = _parse(raw)
    signed = AFTER if latched == NOW else latched + timedelta(minutes=10)
    guard = replace(_parse_state(initial.guard), latched_at=latched)
    before = replace(initial, guard=guard.dump(), watermark=latched)
    if daily:
        before = replace(before, daily_latched_at=latched, daily_latched_on=latched.date())
    assert store.compare_and_set(before._dump(), version)
    service.store, service.before = store, before
    _stop(monkeypatch, service)
    service.archive = pin_successor(monkeypatch, service, signed=signed, approval_id="approval-b", max_daily_loss_usd="18")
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


@pytest.mark.parametrize("service", ["paper", "live"], indirect=True)
@pytest.mark.parametrize("locked", [(NOW, 5, False)], indirect=True)
class TestSameDayReauthorization:
    @pytest.fixture(autouse=True)
    def cumulative_only(self, monkeypatch, service, locked):
        state = _parse(service.store.load()[0])
        assert state.max_loss_latched_at == NOW and state.daily_latched_at is None
        monkeypatch.setattr(route, "_utc_now", service.pilot.runtime.now)
        grants = _count_reserves(monkeypatch)
        yield
        assert not grants and not service.pilot.ib.writes

    @staticmethod
    def _sample(pilot, *, breach):
        pilot.ib.now += timedelta(seconds=10)
        event = pilot.ib.now - timedelta(seconds=8)
        price = 39 if breach else 50
        pilot.quote = replace(pilot.quote, event_time=event, trade_time=event,
                              bid=price - 0.01, ask=price, trade_price=price)
        pilot.ib.values["NetLiquidation"].value = "945" if breach else "1000"
        pilot.ib.values["UnrealizedPnL"].value = "-55" if breach else "0"

    def test_delayed_quote_recheck_holds_original_lease_across_rebound(self, monkeypatch, service, locked):
        pilot = service.pilot
        lease = service.deployment.lease_state
        before = service.store.load()
        self._sample(pilot, breach=True)
        received = pilot.ib.now
        positions = pilot.ib.reqPositions
        reads = 0

        def delay_second_read():
            nonlocal reads
            reads += 1
            if reads == 2:
                pilot.ib.now += timedelta(seconds=2)
            return positions()

        with monkeypatch.context() as delay:
            delay.setattr(pilot.ib, "reqPositions", delay_second_read)
            first = locked()
        assert reads == 2 and first.json["status"] == "blocked"
        mode = service.deployment.mode
        receipt = json.loads(check_call(service.blob, first, "reauthorize", "blocked", mode=mode,
                                        artifact=mode + "/receipts/", received=received))
        checks = receipt["evidence"]["decision"]["pre_trade"]
        assert checks["quote_age_seconds"]["QLD.quote"]["result"] == "failed"
        assert service.store.load() == before
        held = pilot.objects[lease]
        assert json.loads(held)["state"] == "held"

        self._sample(pilot, breach=False)
        retry = locked().json
        assert retry["status"] == "blocked" and retry["reasons"] == ["PILOT_RUN_LEASE_UNAVAILABLE"]
        assert pilot.objects[lease] == held
        entry = run_pilot_rehearsal if mode == "paper" else run_pilot_live
        runtime = replace(service.runtime, guard=pilot.runtime.guard)
        result = entry(signal_date=NOW.date() - timedelta(days=1), runtime=runtime)
        assert result.status == "blocked" and result.reasons == ("PILOT_RUN_LEASE_UNAVAILABLE",)
        assert pilot.objects[lease] == held and service.store.load() == before

    def test_confirmed_breach_keeps_daily_lock_after_rebound(self, service, locked):
        self._sample(service.pilot, breach=True)
        assert locked().json["status"] == "blocked"
        stopped = _parse(service.store.load()[0])
        assert stopped.max_loss_latched_at == NOW and stopped.daily_latched_at == service.pilot.ib.now

        self._sample(service.pilot, breach=False)
        retry = locked().json
        assert retry["status"] == "completed" and retry["reasons"] == ["PILOT_DAILY_LOSS_LATCHED"]
        after = _parse(service.store.load()[0])
        assert after.approval_id == "approval-b" and after.max_loss_latched_at is None
        assert after.daily_latched_at == stopped.daily_latched_at
        assert json.loads(service.pilot.objects[service.deployment.lease_state])["state"] == "released"

    def test_success_without_new_breach_releases_lease(self, service, locked):
        self._sample(service.pilot, breach=False)
        result = locked().json
        assert result["status"] == "completed" and not result["reasons"]
        after = _parse(service.store.load()[0])
        assert after.approval_id == "approval-b" and not after.max_loss_latched_at and not after.daily_latched_at
        assert json.loads(service.pilot.objects[service.deployment.lease_state])["state"] == "released"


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


def _morning(monkeypatch, service, closes=(1000,), **report):
    pilot = service.pilot
    start = NOW + timedelta(days=len(closes))
    _next(pilot, _report(pilot, closes=closes, **report), start)
    monkeypatch.setattr(route, "_utc_now", pilot.runtime.now)
    return start


@pytest.mark.parametrize("locked", [(LATCH, 0, True)], indirect=True)
@pytest.mark.parametrize("service", ["paper", "live"], indirect=True)
@pytest.mark.parametrize("closes", [(1000,), (1000, 1000)])
def test_owner_recovers_before_publishing_each_verified_day(monkeypatch, service, locked, closes):
    start = _morning(monkeypatch, service, closes)
    ns = service.deployment.namespace
    permit = service.permit.load() if service.deployment.mode == "paper" else None
    recover = PilotReservationGuard.recover
    proofs = []

    def verify(guard, *, facts, recovery):
        assert json.loads(service.pilot.objects[service.deployment.lease_state])["state"] == "held"
        guard.session.require_writer_authority()
        assert not recovery.unsubmitted_reservation_ids
        assert facts.loss.observed_at >= start
        before = guard.read_state()
        if recovery.predecessor_json:
            assert before.max_loss_latched_at == LATCH and not proofs
            assert load(ns.baseline_state)[1] == 1 and PilotStore(ns.signal_state).load()[1] == 1
        else:
            assert before.max_loss_latched_at is None
            assert recovery.daily_loss_recovery == "next-day-review"
        proofs.append(recovery)
        return recover(guard, facts=facts, recovery=recovery)

    monkeypatch.setattr(PilotReservationGuard, "recover", verify)
    response = locked()
    assert response.json["status"] == "completed" and not response.json["reasons"], response.json
    state = _parse(service.store.load()[0])
    assert json.loads(service.pilot.objects[service.deployment.lease_state])["state"] == "released"
    assert len(proofs) == 1 + len(closes)
    assert state.approval_id == "approval-b" and state.max_daily_loss_usd == 18
    assert not state.max_loss_latched_at and not state.daily_latched_at and not state.review_required
    saved, version = load(ns.baseline_state)
    assert saved is not None
    assert saved.baseline.trade_date == state.trade_date == start.date() and not saved.staged
    assert version == 1 + 2 * len(closes) and PilotStore(ns.signal_state).load()[1] == 1 + len(closes)
    assert state.initial_nav_usd == service.before.initial_nav_usd and state.review_version > 0
    assert not state.pending and not service.pilot.ib.writes
    if permit:
        assert service.permit.load() == permit
    else:
        service.control.assert_called_once()


@pytest.mark.parametrize("locked", [(LATCH, 0, True)], indirect=True)
@pytest.mark.parametrize("fault", ["evidence", "loss", "daily", "close", "enabled", "unreadable", "quotes", "closed"])
def test_overnight_refusals_keep_both_locks_and_old_book(monkeypatch, service, locked, fault):
    _morning(monkeypatch, service, closes=(1020,) if fault == "daily" else (1000,),
             cash="999" if fault == "close" else "1000")
    if fault == "evidence":
        del service.docs[REAUTHORIZATION]
    elif fault == "loss":
        service.pilot.ib.values["NetLiquidation"].value = "940"
        service.pilot.ib.values["UnrealizedPnL"].value = "-60"
    elif fault == "daily":
        service.pilot.ib.values["UnrealizedPnL"].value = "-20"
    elif fault in ("enabled", "unreadable"):
        text = json.dumps(dict(schema_version="pilot-paper-permit.v1", enabled=True, stop_revision=2))
        assert service.permit.compare_and_set(text if fault == "enabled" else "{}", 1)
    elif fault == "quotes":
        service.pilot.quote = replace(service.pilot.quote, event_time=NOW)
    elif fault == "closed":
        monkeypatch.setattr(route, "_utc_now", lambda: NOW.replace(hour=22))
    permit = service.permit.load()
    monkeypatch.setattr(PilotReservationGuard, "recover", recover := Mock(side_effect=AssertionError))
    response = locked()
    assert response.json["status"] == ("skipped" if fault == "closed" else "blocked")
    recover.assert_not_called()
    assert _parse(service.store.load()[0]) == service.before and service.permit.load() == permit
    ns = service.deployment.namespace
    assert load(ns.baseline_state)[1] == PilotStore(ns.signal_state).load()[1] == 1


def test_successor_signed_before_lock_cannot_publish_a_new_day(monkeypatch, service, locked):
    _morning(monkeypatch, service)
    state = service.before
    guard = replace(_parse_state(state.guard), latched_at=LATCH)
    locked_state = replace(state, guard=guard.dump(), watermark=LATCH)
    assert service.store.compare_and_set(locked_state._dump(), service.store.load()[1])
    result = locked()
    assert result.json["status"] == "blocked"
    after = _parse(service.store.load()[0])
    assert after.max_loss_latched_at == LATCH and after.daily_latched_at == state.daily_latched_at
    assert after.approval_id == state.approval_id and after.trade_date == state.trade_date
    ns = service.deployment.namespace
    assert load(ns.baseline_state)[1] == PilotStore(ns.signal_state).load()[1] == 1


def _pin_limits(monkeypatch, service, data):
    service.docs[LIMITS_NAME] = data
    monkeypatch.setenv(PREFIX + "LIMITS_SHA256", sha256(data).hexdigest())


@pytest.mark.parametrize("locked", [(LATCH, 5, True)], indirect=True)
@pytest.mark.parametrize("raised_limit", [False, True])
def test_rebound_cannot_replace_the_current_day_loss_during_reauthorization(monkeypatch, service, locked, raised_limit):
    pilot = service.pilot
    original = service.docs[LIMITS_NAME]
    if raised_limit:
        higher = json.loads(original) | {"max_daily_loss_usd": "25"}
        _pin_limits(monkeypatch, service, json.dumps(higher).encode())
    morning = _morning(monkeypatch, service, shares=5, cash="750")
    pilot.quote = replace(pilot.quote, bid=45.99, ask=46, trade_price=46)
    pilot.ib.values["NetLiquidation"].value = "980"
    pilot.ib.values["UnrealizedPnL"].value = "-20"
    permit = service.permit.load()
    seen = []
    evaluate = PilotReservationGuard._evaluate_loss

    def observe(guard, facts, now, *args, **kwargs):
        result = evaluate(guard, facts, now, *args, **kwargs)
        seen.append(result[0].reasons)
        return result

    monkeypatch.setattr(PilotReservationGuard, "_evaluate_loss", observe)
    assert locked().json["status"] == "blocked"
    if raised_limit:
        assert seen[0] == () and service.before.max_daily_loss_usd == 20
        _pin_limits(monkeypatch, service, original)
    else:
        assert seen == [("PILOT_DAILY_LOSS_LATCHED",)]
        assert _parse(service.store.load()[0]) == service.before
    state = _parse(service.store.load()[0])
    assert state.max_loss_latched_at == state.daily_latched_at == LATCH
    holder = pilot.objects[service.deployment.lease_state]
    assert json.loads(holder)["state"] == "held"
    _next(pilot, pilot.runtime.read_flex(), morning + timedelta(minutes=5))
    pilot.quote = replace(pilot.quote, bid=49.99, ask=50, trade_price=50)
    pilot.ib.values["NetLiquidation"].value = "1000"
    pilot.ib.values["UnrealizedPnL"].value = "0"
    assert locked().json["status"] == "blocked"
    assert pilot.objects[service.deployment.lease_state] == holder
    assert _parse(service.store.load()[0]) == state and service.permit.load() == permit


@pytest.mark.parametrize("locked", [(LATCH, 0, True)], indirect=True)
@pytest.mark.parametrize("closes", [(1000,), (1000, 1000)])
def test_owner_holds_lease_through_final_publication(monkeypatch, service, locked, closes):
    morning = _morning(monkeypatch, service, closes)
    publish = roll.roll_signal

    def interrupt(uri, registration, tier, candidate, *args, **kwargs):
        if candidate.trade_date == morning.date():
            raise TimeoutError
        return publish(uri, registration, tier, candidate, *args, **kwargs)

    monkeypatch.setattr(roll, "roll_signal", interrupt)
    assert locked().json["status"] == "blocked"
    state = _parse(service.store.load()[0])
    assert state.approval_id == "approval-b" and state.trade_date == morning.date()
    staged = load(service.deployment.namespace.baseline_state)[0]
    assert staged is not None and staged.staged
    holder = service.pilot.objects[service.deployment.lease_state]
    assert json.loads(holder)["state"] == "held"
    assert locked().json["reasons"] == ["PILOT_RUN_LEASE_UNAVAILABLE"]
    assert service.pilot.objects[service.deployment.lease_state] == holder
