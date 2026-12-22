"""Status inputs from protected synthetic objects, the real calendar and QPK readers."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
from importlib.metadata import version
import json
from unittest.mock import Mock

import pytest
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common.runtime_control_client import PilotControlRejected
from quant_platform_kit.risk.fuse_readback_store import PilotFuseRejected, load_pilot_fuse_readback

from interactive_brokers_platform.application import v2_pilot_status as status
from interactive_brokers_platform.application.v2_pilot_baseline import load
from interactive_brokers_platform.application.v2_pilot_wiring_config import PREFIX, PilotWiringError, load_deployment
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests.pilot_live_support import Harness
from tests.test_v2_pilot_config import ACCOUNT, BINDING, NOW
from tests.test_v2_pilot_facts import DAY
from tests.test_v2_pilot_flex import SECRETS, _session, _xml
from tests.test_v2_pilot_wiring import B, _lease, env, live_env, reason, wire
from tests.test_v2_pre_submit_guard import PILOT_STATE_URI

PERMIT = PILOT_STATE_URI + ".permit"
VERSION = version("pandas_market_calendars")


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(status, "_SOURCES", {})
    monkeypatch.setattr(status, "_STOPS", {})


def _wiring(p, **changes):
    paper = p.runtime.control_env is None
    raw = env() if paper else live_env()
    uri = raw[PREFIX + "FUSE_URI"]
    docs = {k: v.encode() for k, v in p.docs.items()}
    name = "pilot-execution-limits.v1"
    docs[name] = json.dumps(json.loads(docs[name]) | dict(fuse_source=uri)).encode()
    docs["fuse"] = json.dumps(p.fuse).encode()
    settings = dict(
        ACCOUNT_ID=p.ns.account_id, TARGET_ID=p.target, CAPITAL_STATE=p.ns.capital_state,
        LEASE_STATE=_lease(raw[PREFIX + "EXECUTION_MARKER"], p.ns.account_id),
        BASELINE_STATE=p.ns.baseline_state, LIMITS_SHA256=sha256(docs[name]).hexdigest(),
        CAP_SHA256=sha256(docs["pilot-live-cap.v1"]).hexdigest(), REGISTRATION_SHA256="c" * 64,
        FUSE_SPEC_DIGEST="test-spec", FUSE_PRODUCER_VERSION="test-producer",
    )
    if paper:
        settings["STOP_OBJECT"] = PERMIT
    raw.update({PREFIX + k: v for k, v in (settings | changes).items()})
    return wire(raw, objects=docs, port=4002 if paper else 4001, accounts=(p.ns.account_id,))


def _read(source):
    return load_pilot_fuse_readback(source=source, expected_binding=BINDING, trade_date=DAY, now=NOW)


@pytest.mark.parametrize("paper", [True, False])
def test_status_inputs_bind_both_flex_queries_gap_and_approved_source(monkeypatch, paper):
    p = Harness(monkeypatch, paper=paper)
    wiring = _wiring(p)
    inputs = wiring.status_inputs(p.runtime.now, SECRETS)
    assert (inputs["paper_permit"] is not None) == paper
    assert inputs["read_order_keys"]() == {}
    assert inputs["max_observation_gap"] == p.runtime.max_observation_gap
    source = inputs["fuse"]
    assert source.uri == wiring.deployment.fuse_uri and source.calendar_version == VERSION
    assert type(source.max_fuse_age_seconds) is int and source.max_fuse_age_seconds == 120
    assert _read(source).readback.session_state == "regular"
    assert wiring.status_inputs(p.runtime.now, SECRETS)["fuse"] is source
    assert source.latest_generated_at == NOW - timedelta(seconds=5)
    report = p.runtime.read_flex()
    confirmations = _xml().replace(ACCOUNT, p.ns.account_id)
    _session(monkeypatch, report.content, confirmations.encode())
    assert inputs["read_flex"]().content == report.content
    assert not inputs["read_trade_confirmations"](NOW - timedelta(days=1), NOW - timedelta(hours=10)).rows


@pytest.mark.parametrize("fault", ["account", "pin", "gap", "age", "uri", "producer", "calendar"])
def test_source_refuses_binding_drift(monkeypatch, fault):
    p = Harness(monkeypatch, paper=True)
    p.seed_baseline()
    wiring = _wiring(p)
    limits = wiring.load_config(NOW).limits
    status.fuse_source(wiring, limits, DAY)
    if fault == "account":
        saved, gen = load(p.ns.baseline_state)
        assert saved
        other = replace(saved, baseline=replace(saved.baseline, account_id="foreign"))
        assert GcsPilotCapStateStore(p.ns.baseline_state).compare_and_set(other.dump(), gen)
    if fault in ("pin", "gap", "producer"):
        settings = {"pin": {"REGISTRATION_SHA256": "a" * 64}, "gap": {"MAX_OBSERVATION_GAP_SECONDS": "121"},
                    "producer": {"FUSE_PRODUCER_VERSION": "other"}}
        wiring = _wiring(p, **settings[fault])
    if fault == "age":
        limits = replace(limits, max_fuse_age_seconds=Decimal("1.5"))
    if fault == "uri":
        limits = replace(limits, fuse_source=B + "other")
    if fault == "calendar":
        limits = replace(limits, calendar_version="incorrect")
    with pytest.raises((PilotWiringError, PilotFuseRejected)):
        status.fuse_source(wiring, limits, DAY)


def test_rebuilding_inputs_preserves_in_process_fuse_watermark(monkeypatch):
    p = Harness(monkeypatch, paper=True)
    wiring = _wiring(p)
    source = wiring.status_inputs(p.runtime.now, SECRETS)["fuse"]
    _read(source)
    p.seed_baseline()
    p.fuse["generated_at"] = (NOW - timedelta(seconds=10)).isoformat()
    source.gcs_reader = lambda *_: json.dumps(p.fuse).encode()
    with pytest.raises(PilotFuseRejected, match="STALE"):
        _read(wiring.status_inputs(p.runtime.now, SECRETS)["fuse"])
    assert source.latest_generated_at == NOW - timedelta(seconds=5)


def test_account_separation_half_days_and_closures(monkeypatch):
    paper = Harness(monkeypatch, paper=True)
    live = Harness(monkeypatch)
    wiring = _wiring(paper)
    limits = wiring.load_config(NOW).limits
    source = status.fuse_source(wiring, limits, DAY)
    assert source is not _wiring(live).status_inputs(live.runtime.now, SECRETS)["fuse"]
    assert status.fuse_source(wiring, limits, date(2026, 11, 27)) is source
    assert source.session_state == "half_day"
    assert status.fuse_source(wiring, limits, DAY).session_state == "regular"
    with pytest.raises(PilotFuseRejected):
        status.session_state(date(2026, 12, 25), VERSION)
    monkeypatch.setattr(status, "resolve_market_session", lambda **_: (None, TimeoutError()))
    with pytest.raises(PilotFuseRejected):
        status.session_state(date(2026, 12, 22), VERSION)


def _text(revision: object = 1, enabled: object = True, **extra):
    return json.dumps(dict(schema_version="pilot-paper-permit.v1", enabled=enabled, stop_revision=revision, **extra))


def _write(text):
    store = GcsPilotCapStateStore(PERMIT)
    assert store.compare_and_set(text, store.load()[1])


def test_permit_object_is_isolated_and_paper_only():
    for invalid in ("paper-stop", B + "a/", B + "a/../x"):
        assert reason(env(STOP_OBJECT=invalid)) == "malformed"
    for overlap in ("live/marker/x", "paper/fuse", "paper/capital.initialized", "paper/halt"):
        assert reason(env(STOP_OBJECT=B + overlap)) == "namespace_overlap"
    with pytest.raises(PilotWiringError):
        status.paper_permit_reader(load_deployment(live_env()), lambda: NOW)


@pytest.mark.parametrize("text", [
    None, "[]", "{", "{}", _text().replace("permit.v1", "permit.v2"),
    _text(0), _text(-1), _text(True), _text(1.0), _text("1"), _text(enabled=False),
    _text(enabled=1), _text(enabled="yes"), _text(extra=1), _text().replace("{", '{"enabled":false,'),
])
def test_missing_disabled_or_invalid_paper_object(monkeypatch, text):
    p = Harness(monkeypatch, paper=True)
    if text:
        _write(text)
    read = status.paper_permit_reader(_wiring(p).deployment, p.runtime.now)
    with pytest.raises(PilotControlRejected):
        read()


def test_permit_revision_survives_reader_rebuild_and_disabled_reads(monkeypatch):
    p = Harness(monkeypatch, paper=True)
    deployment = _wiring(p).deployment
    read = status.paper_permit_reader(deployment, p.runtime.now)
    _write(_text(8))
    first = read()
    p.ib.now += timedelta(seconds=1)
    assert first.updated_at == read().updated_at and first.as_of < read().as_of
    for text in (_text(9, False), _text(9), _text(8)):
        _write(text)
        with pytest.raises(PilotControlRejected):
            status.paper_permit_reader(deployment, p.runtime.now)()
    _write(_text(10))
    assert read().stop_revision == 10
    for generation in (True, 0, -1, "1", 5):
        monkeypatch.setattr(GcsPilotCapStateStore, "load", Mock(return_value=(_text(11), generation)))
        with pytest.raises(PilotControlRejected):
            read()
    monkeypatch.setattr(GcsPilotCapStateStore, "load", Mock(side_effect=TimeoutError()))
    with pytest.raises(PilotControlRejected):
        read()


@pytest.mark.parametrize("change", ["same", "stop", "stop-start", "rewrite", "missing"])
def test_paper_batch_requires_the_same_version_through_dispatch(monkeypatch, change):
    p = Harness(monkeypatch, paper=True)
    p.initialize()
    read = status.paper_permit_reader(_wiring(p).deployment, p.runtime.now)
    p.runtime = replace(p.runtime, paper_permit=read)
    _write(_text())

    def update():
        if change in ("stop", "stop-start"):
            _write(_text(2, False))
        if change == "stop-start":
            _write(_text(3))
        if change == "rewrite":
            _write(_text())
        if change == "missing":
            monkeypatch.setattr(GcsPilotCapStateStore, "load", Mock(side_effect=TimeoutError()))

    p.ib.on_qualify = update
    receipt = run_pilot_rehearsal(signal_date=DAY, runtime=p.runtime)
    assert (receipt.status == "completed") == (change == "same"), receipt.reasons
    assert len(p.ib.writes) == int(change == "same") and not p.reads
