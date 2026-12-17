"""Offline FUSE publication against QPK's actual guard, CAS store and reader."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from importlib.metadata import version
import json
from multiprocessing import get_context
from unittest.mock import Mock

import pytest
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common.execution_state import ExecutionMarkerStore
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard
from quant_platform_kit.risk.fuse_readback_store import PilotFuseRejected, PilotFuseSource, load_pilot_fuse_readback
from quant_platform_kit.risk.pilot_live_cap import _parse_state

from interactive_brokers_platform.application import v2_pilot_fuse as fuse
from interactive_brokers_platform.application import v2_pilot_route_auth as auth
from interactive_brokers_platform.application.v2_pilot_wiring import PilotWiring
from interactive_brokers_platform.application.v2_pilot_wiring_config import PREFIX, PilotWiringError, load_deployment
from tests.pilot_live_support import Harness, Objects
from tests.test_v2_pilot_config import BINDING, CAP, LIMITS, NOW
from tests.test_v2_pilot_wiring import env, live_env
from tests.test_v2_pre_submit_guard import PILOT_STATE_URI

URI = PILOT_STATE_URI + ".fuse"
SPEC = sha256(fuse.SPEC_PATH.read_bytes()).hexdigest()
CALENDAR = version("pandas_market_calendars")
LATER = NOW + timedelta(seconds=1)


def _settings():
    return env(CAPITAL_STATE=PILOT_STATE_URI, FUSE_URI=URI, FUSE_SPEC_DIGEST=SPEC,
               FUSE_PRODUCER_VERSION=fuse.PRODUCER_VERSION)


def _wiring(settings=None, **overrides):
    limits = dict(LIMITS, calendar_version=CALENDAR, fuse_source=URI) | overrides
    raw = json.dumps(limits).encode()
    docs = {"pilot-live-cap.v1": CAP.encode(), "pilot-execution-limits.v1": raw}
    config = {PREFIX + "LIMITS_SHA256": sha256(raw).hexdigest()} | (settings or {})
    deployment = load_deployment(_settings() | config)
    return PilotWiring(deployment, lambda uri: docs[uri.rsplit("/", 1)[1]])


@pytest.fixture
def pilot(monkeypatch):
    monkeypatch.setattr(fuse, "_utc_now", lambda: NOW)
    p = Harness(monkeypatch, paper=True)
    p.initialize()
    return p


def _text() -> str:
    text, _ = GcsPilotCapStateStore(URI).load()
    assert text
    return text


def _read(now: datetime = NOW, session="regular"):
    source = PilotFuseSource(URI, lambda *_: _text().encode(), SPEC, CALENDAR, fuse.PRODUCER_VERSION, session, 120)
    return load_pilot_fuse_readback(source=source, expected_binding=BINDING, trade_date=now.date(), now=now)


def _assert_blocked(now=NOW, *, reason=None):
    data = json.loads(_text())
    assert data["loss_breakers_armed"] is (reason is None)
    assert data.get("reason") == reason
    record = data["readback"]
    assert record["fuse_level"] == "L1" and record["fuse_latched"] is True
    assert record["blocks_orders"] is True and record["blocks_eligibility"] is True
    rejection = "FUSE_STATE_PRODUCER_INVALID" if reason else "FUSE_ORDERS_BLOCKED"
    with pytest.raises(PilotFuseRejected, match=rejection):
        _read(now)


def test_healthy_approved_observation_only_writes_fuse(pilot):
    spec = json.loads(fuse.SPEC_PATH.read_bytes())
    assert spec["schema_version"] == "pilot-fuse-spec.v1" and spec["producer_version"] == fuse.PRODUCER_VERSION
    store = GcsPilotCapStateStore(URI)
    bucket = store._get_client().bucket_instance
    versions, journal = bucket.generations.copy(), dict(pilot.objects)
    fuse.publish(_wiring(), NOW)
    assert bucket.generations == versions | {store._object_name: 1}
    assert pilot.objects == journal and not pilot.ib.writes and not pilot.reads
    evidence = _read()
    assert evidence.generated_at == NOW and evidence.valid_until == NOW + timedelta(seconds=120)
    assert evidence.readback.fuse_level == "L0" and not evidence.readback.fuse_latched
    with pytest.raises(PilotFuseRejected, match="STALE"):
        _read(evidence.valid_until)


@pytest.mark.parametrize("cause", ["cumulative", "daily", "evidence", "review", "incomplete"])
def test_each_trip_independently_blocks_the_real_reader(pilot, monkeypatch, cause):
    state = pilot.risk.read_state()
    changes = {
        "cumulative": dict(guard=replace(_parse_state(state.guard), latched_at=NOW).dump()),
        "daily": dict(daily_latched_on=NOW.date(), daily_latched_at=NOW),
        "evidence": dict(loss_evidence_stopped_at=NOW),
        "review": dict(review_required=True),
        "incomplete": dict(init_incomplete=True),
    }
    monkeypatch.setattr(PilotReservationGuard, "read_state", lambda _: replace(state, **changes[cause]))
    fuse.publish(_wiring(), NOW)
    _assert_blocked()


def _save(state):
    store = GcsPilotCapStateStore(PILOT_STATE_URI)
    assert store.compare_and_set(state._dump(), store.load()[1])


def _restart(client):
    # A fresh interpreter sees only the synthetic durable objects.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(fuse, "_utc_now", lambda: LATER)
        patch.setattr(GcsPilotCapStateStore, "_get_client", lambda _: client)
        patch.setattr(ExecutionMarkerStore, "_object_store", lambda _: Objects())
        fuse.publish(_wiring(), LATER)
        _assert_blocked(LATER)
        return client


def test_trip_survives_fresh_process_until_guard_clears(pilot, monkeypatch):
    healthy = pilot.risk.read_state()
    _save(replace(healthy, daily_latched_on=NOW.date(), daily_latched_at=NOW))
    fuse.publish(_wiring(), NOW)
    _assert_blocked()
    store = GcsPilotCapStateStore(URI)
    with get_context("spawn").Pool(1) as pool:
        client = pool.apply(_restart, (store._get_client(),))
    monkeypatch.setattr(GcsPilotCapStateStore, "_get_client", lambda _: client)
    assert GcsPilotCapStateStore(URI).load()[1] == 2
    _save(healthy)
    after = LATER + timedelta(seconds=1)
    fuse.publish(_wiring(), after)
    assert _read(after).readback.fuse_level == "L0"


def test_prior_session_daily_latch_does_not_prevent_day_recovery(pilot):
    yesterday = NOW - timedelta(days=1)
    _save(replace(pilot.risk.read_state(), trade_date=yesterday.date(),
                  daily_latched_on=yesterday.date(), daily_latched_at=yesterday))
    fuse.publish(_wiring(), NOW)
    assert _read().readback.fuse_level == "L0"


def test_unreadable_guard_supersedes_healthy_evidence(pilot):
    fuse.publish(_wiring(), NOW)
    store = GcsPilotCapStateStore(PILOT_STATE_URI)
    assert store.compare_and_set("invalid", store.load()[1])
    fuse.publish(_wiring(), LATER)
    _assert_blocked(LATER, reason="GUARD_UNREADABLE")


def test_unexpected_guard_failure_is_redacted(pilot, monkeypatch):
    fuse.publish(_wiring(), NOW)
    monkeypatch.setattr(PilotReservationGuard, "read_state", Mock(side_effect=TimeoutError("private detail")))
    fuse.publish(_wiring(), LATER)
    assert "private detail" not in _text()
    _assert_blocked(LATER, reason="OBSERVATION_FAILED")


@pytest.mark.parametrize("field", ["max_daily_loss_usd", "max_loss", "binding"])
def test_armed_requires_both_positive_limits_and_account_binding(pilot, monkeypatch, field):
    wiring = _wiring()
    config = wiring.load_config(NOW)
    limits, cap = config.limits, config.limits.cap_record
    if field == "max_daily_loss_usd":
        limits = replace(limits, max_daily_loss_usd=Decimal(0))
    elif field == "max_loss":
        limits = replace(limits, cap_record=replace(cap, max_loss=Decimal(0)))
    else:
        limits = replace(limits, cap_record=replace(cap, binding=replace(BINDING, strategy_id="other")))
    monkeypatch.setattr(PilotWiring, "load_config", lambda *_: replace(config, limits=limits))
    fuse.publish(wiring, NOW)
    _assert_blocked(reason="LOSS_LIMITS_UNBOUND")


@pytest.mark.parametrize("pin", ["FUSE_PRODUCER_VERSION", "FUSE_SPEC_DIGEST", "LIMITS_SHA256", "CAP_SHA256"])
def test_pin_mismatch_does_not_write(pilot, pin):
    with pytest.raises(ValueError):
        fuse.publish(_wiring({PREFIX + pin: "a" * 64}), NOW)
    assert GcsPilotCapStateStore(URI).load() == (None, 0)


@pytest.mark.parametrize("limits", [
    dict(fuse_source=URI + ".other"), dict(max_fuse_age_seconds=1.5), dict(calendar_version="other"),
])
def test_unusable_approval_does_not_write(pilot, limits):
    with pytest.raises((PilotWiringError, PilotFuseRejected)):
        fuse.publish(_wiring(**limits), NOW)
    assert GcsPilotCapStateStore(URI).load() == (None, 0)


@pytest.mark.parametrize("now", [
    NOW.replace(hour=14, minute=29), NOW.replace(hour=21), NOW.replace(day=6),
    NOW.replace(day=25), NOW.replace(month=11, day=27, hour=18),
])
def test_closed_sessions_are_no_ops(monkeypatch, now):
    read = Mock(side_effect=AssertionError)
    wiring = PilotWiring(load_deployment(_settings()), read)
    monkeypatch.setattr(GcsPilotCapStateStore, "load", read)
    fuse.publish(wiring, now)
    read.assert_not_called()


def test_early_close_uses_half_day(pilot, monkeypatch):
    now = NOW.replace(month=11, day=27)
    monkeypatch.setattr(fuse, "_utc_now", lambda: now)
    config = _wiring().load_config(NOW)
    monkeypatch.setattr(PilotWiring, "load_config", lambda *_: config)
    fuse.publish(_wiring(), now)
    assert _read(now, "half_day").readback.session_state == "half_day"


@pytest.fixture(params=[
    (NOW.replace(hour=21), "regular"),
    (NOW.replace(month=11, day=27, hour=18), "half_day"),
])
def session_close(request, pilot, monkeypatch):
    close, session = request.param
    if session == "half_day":
        # The synthetic approvals cover December, after the November early close.
        config = _wiring().load_config(NOW)
        monkeypatch.setattr(PilotWiring, "load_config", lambda *_: config)
    monkeypatch.setattr(fuse, "_utc_now", lambda: close - timedelta(seconds=1))
    return close, session


@pytest.mark.parametrize("delay_seconds", [1, 2])
def test_guard_read_reaching_or_crossing_close_skips_cas(session_close, monkeypatch, delay_seconds):
    monkeypatch.setattr(fuse, "authenticate_scheduler", lambda: True)
    close, _ = session_close
    wiring = _wiring()
    monkeypatch.setattr(fuse, "load_deployment", lambda: wiring.deployment)
    monkeypatch.setattr(fuse, "PilotWiring", lambda _: wiring)
    read_state = PilotReservationGuard.read_state
    started = close - timedelta(seconds=1)

    def delayed_read(guard):
        state = read_state(guard)
        monkeypatch.setattr(fuse, "_utc_now", lambda: started + timedelta(seconds=delay_seconds))
        return state

    monkeypatch.setattr(PilotReservationGuard, "read_state", delayed_read)
    cas = Mock()
    monkeypatch.setattr(GcsPilotCapStateStore, "compare_and_set", cas)
    result = fuse.handle_pilot_fuse()
    assert fuse._utc_now() == started + timedelta(seconds=delay_seconds)
    cas.assert_not_called()
    assert result == ("OK", 200)
    assert GcsPilotCapStateStore(URI).load() == (None, 0)


def test_last_second_evidence_expires_at_close(session_close):
    close, session = session_close
    now = close - timedelta(seconds=1)
    fuse.publish(_wiring(), now)
    evidence = _read(now, session)
    assert evidence.generated_at == now and evidence.valid_until == close
    with pytest.raises(PilotFuseRejected, match="STALE"):
        _read(close, session)


@pytest.mark.parametrize("value", [
    NOW.isoformat(), LATER.isoformat(), NOW.astimezone(timezone(timedelta(hours=-5))).isoformat(),
    "not-a-time", "2026-01-01", None,
])
def test_regression_equality_and_unknown_timestamp_preserve_object(pilot, value):
    store = GcsPilotCapStateStore(URI)
    document = json.dumps({"generated_at": value})
    assert store.compare_and_set(document, 0)
    with pytest.raises((TypeError, ValueError)):
        fuse.publish(_wiring(), NOW)
    assert store.load() == (document, 1)


@pytest.mark.parametrize("existing", [True, False])
def test_overlapping_producers_cannot_overwrite_a_trip_with_an_older_sample(pilot, monkeypatch, existing):
    if existing:
        fuse.publish(_wiring(), NOW - timedelta(seconds=1))
    original = PilotReservationGuard.read_state

    def pause_after_snapshot(guard):
        healthy = original(guard)
        monkeypatch.setattr(PilotReservationGuard, "read_state", original)
        _save(replace(healthy, daily_latched_at=NOW, daily_latched_on=NOW.date()))
        fuse.publish(_wiring(), LATER)
        return healthy

    monkeypatch.setattr(PilotReservationGuard, "read_state", pause_after_snapshot)
    with pytest.raises(PilotWiringError, match="unconfirmed"):
        fuse.publish(_wiring(), NOW)
    _assert_blocked(LATER)
    assert GcsPilotCapStateStore(URI).load()[1] == 1 + int(existing)


def test_timed_out_cas_cannot_land_after_next_publication(pilot, monkeypatch):
    fuse.publish(_wiring(), NOW - timedelta(seconds=1))
    cas = GcsPilotCapStateStore.compare_and_set
    pending = Mock(side_effect=TimeoutError)
    with monkeypatch.context() as patch:
        patch.setattr(GcsPilotCapStateStore, "compare_and_set", pending)
        with pytest.raises(TimeoutError):
            fuse.publish(_wiring(), NOW)
    pending.assert_called_once()
    _save(replace(pilot.risk.read_state(), review_required=True, last_gap_at=NOW))
    fuse.publish(_wiring(), LATER)
    assert not cas(GcsPilotCapStateStore(URI), *pending.call_args.args)
    _assert_blocked(LATER)


def test_write_requires_exact_readback_even_if_json_equivalent(pilot, monkeypatch):
    cas = GcsPilotCapStateStore.compare_and_set
    monkeypatch.setattr(GcsPilotCapStateStore, "compare_and_set",
                        lambda store, text, generation: cas(store, text + " ", generation))
    with pytest.raises(PilotWiringError, match="unconfirmed"):
        fuse.publish(_wiring(), NOW)


@pytest.mark.parametrize("settings", [env, live_env])
def test_pilot_post_uses_only_deployment_and_reports_uncertainty(strategy_module_factory, monkeypatch, settings):
    client = strategy_module_factory(**settings()).app.test_client()
    monkeypatch.setenv(PREFIX + "OIDC_AUDIENCE", "https://synthetic.invalid")
    monkeypatch.setenv(PREFIX + "CALLER_SUBJECTS", "scheduler")
    verifier = Mock(return_value={"iss": "accounts.google.com", "sub": "scheduler"})
    monkeypatch.setattr(auth.id_token, "verify_oauth2_token", verifier)
    headers = {"Authorization": "Bearer synthetic"}
    publish = Mock()
    monkeypatch.setattr(fuse, "publish", publish)
    assert client.get("/v2-pilot-fuse").status_code == 405
    assert client.post("/v2-pilot-fuse", json={}).status_code == 403
    publish.assert_not_called()
    body = {"fuse_uri": "other", "generated_at": "other"}
    assert client.post("/v2-pilot-fuse", headers=headers, json=body).status_code == 200
    publish.assert_called_once()
    wiring, instant = publish.call_args.args
    assert wiring.deployment.fuse_uri == settings()[PREFIX + "FUSE_URI"]
    assert instant.tzinfo is timezone.utc
    publish.side_effect = TimeoutError("private detail")
    response = client.post("/v2-pilot-fuse", headers=headers)
    assert response.status_code == 503 and b"private detail" not in response.data
