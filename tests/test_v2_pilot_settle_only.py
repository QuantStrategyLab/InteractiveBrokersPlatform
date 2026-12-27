"""Pause, drain and resume with the real lease, account journal and synthetic broker."""

from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
import json
import sys
from unittest.mock import Mock

import ib_insync
import pytest
from ib_insync import Position, Stock
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common.execution_state import AccountSubmissionSession
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard

from interactive_brokers_platform.application import v2_pilot_live_factory as factory
from interactive_brokers_platform.application import v2_pilot_ops_status as ops
from interactive_brokers_platform.application import v2_pilot_settlement as settlement
from interactive_brokers_platform.application import v2_pilot_status as status
from interactive_brokers_platform.application.v2_pilot_assembly import build_pilot_runtime
from interactive_brokers_platform.application.v2_pilot_baseline import REVIEW
from interactive_brokers_platform.application.v2_pilot_wiring_config import PREFIX
from interactive_brokers_platform.entrypoints import v2_pilot_execute_route as route
from interactive_brokers_platform.entrypoints.v2_pilot_live import run_pilot_live
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests.test_v2_pilot_config import NOW
from tests.test_v2_pilot_day_roll import NEXT, _assert_lease_refuses, _harness, _next, _report, _trade
from tests.test_v2_pilot_execute_route import RELEASE, service as execution_service  # noqa: F401
from tests.test_v2_pilot_facts import DAY
from tests.test_v2_pilot_flex import SECRETS
from tests.test_v2_pilot_observe_route import HEADERS
from tests.test_v2_pilot_per_call import _call, _configure, _fill_buy
from tests.test_v2_pilot_requote import _closed, _requests, _tick, _working
from tests.test_v2_pilot_status import PERMIT, _wiring
from tests.test_v2_pilot_status_route import _service


def _run(p):
    entry = run_pilot_rehearsal if p.runtime.paper_permit else run_pilot_live
    return entry(signal_date=DAY, runtime=p.runtime)


def _pause(p, *, unreadable=False):
    disabled = status.PaperPermitDisabled if p.runtime.paper_permit else status.PermitDisabled
    error = TimeoutError() if unreadable else disabled()
    name = "paper_permit" if p.runtime.paper_permit else "live_permit"
    p.runtime = replace(p.runtime, settle_only=True, **{name: Mock(side_effect=error)})


def _resume(p):
    if p.runtime.paper_permit:
        p.runtime = replace(p.runtime, paper_permit=p.paper_permit)
    else:
        p.runtime = replace(p.runtime, live_permit=p.live_permit)


@pytest.fixture(params=[True, False], ids=["paper", "live"])
def pilot(monkeypatch, request):
    p = _harness(monkeypatch, paper=request.param)
    p.runtime = replace(p.runtime, max_observation_gap=timedelta(seconds=1200))
    _configure(p, {"QLD": 0.1})
    return p


def _forbid(monkeypatch, p):
    def fail(*args, **kwargs):
        pytest.fail("order authority during settlement")

    for obj, names in (
        (p.ib, ("placeOrder", "cancelOrder")),
        (AccountSubmissionSession, ("reserve", "reserve_reduction")),
        (PilotReservationGuard, ("reserve_order",)),
        (factory, ("PilotPlanning", "SessionGuardedExecutionPort", "V2PreSubmitGuardedExecutionPort")),
    ):
        for name in names:
            monkeypatch.setattr(obj, name, fail)


def _settled(p, control="permit", state="off"):
    receipt = _run(p)
    assert receipt.status == "completed" and receipt.reasons == ("PILOT_SETTLE_ONLY",), receipt
    e = receipt.evidence
    assert e.decision.settle_only == {control: state}
    assert e.place_calls == e.cancel_calls == e.reserved == 0
    assert e.decision.attempt_id is e.decision.reservation_id is e.planned is None
    return e


@pytest.mark.parametrize("mode", ["paper", "live"])
@pytest.mark.parametrize("value", [None, "True", "true ", "1", "true"])
def test_exact_deployment_option(monkeypatch, mode, value):
    p = _harness(monkeypatch, paper=mode == "paper")
    monkeypatch.setattr(status, "_SOURCES", {})
    wiring = _wiring(p, SETTLE_ONLY=value)
    env = SECRETS | ({} if value is None else {PREFIX + "SETTLE_ONLY": value})
    runtime = build_pilot_runtime(wiring, now=p.runtime.now, strategy_release=RELEASE, environ=env)
    assert runtime.settle_only is (value == "true")


@pytest.mark.parametrize("execution_service", ["paper", "live"], indirect=True)
@pytest.mark.parametrize("unreadable", [True, False])
def test_scheduled_pause_has_distinct_nonfailure_receipts(monkeypatch, execution_service, unreadable):  # noqa: F811
    service = execution_service
    monkeypatch.setitem(sys.modules, "ib_insync", ib_insync)
    paper = service.mode == "paper"
    p = _harness(monkeypatch, paper=paper)
    p.initialize()
    _pause(p, unreadable=unreadable)
    _forbid(monkeypatch, p)
    monkeypatch.setattr(route, "build_pilot_runtime", Mock(return_value=p.runtime))
    service.run.side_effect = run_pilot_rehearsal if paper else run_pilot_live
    response = service.client.post(service.path, headers=HEADERS, json={})
    assert response.status_code == 200
    artifact, call = [json.loads(c.args[0]) for c in service.blob.return_value.upload_from_string.call_args_list]
    assert artifact["call_id"] == call["call_id"]
    assert call["outcome"] == artifact["status"] == "completed"
    assert call["reasons"] == artifact["reasons"] == response.json["reasons"] == ["PILOT_SETTLE_ONLY"]
    expected = {"permit": "unavailable" if unreadable else "off"}
    assert artifact["evidence"]["decision"]["settle_only"] == call["settle_only"] == response.json["settle_only"] == expected


@pytest.mark.parametrize("timeout", [True, False])
def test_console_refusal_never_builds_a_port(monkeypatch, timeout):
    p = _harness(monkeypatch)
    p.initialize()
    p.runtime = replace(p.runtime, settle_only=True)
    p.control.update(halted=True, stop_revision=2)
    p.timeout = timeout
    _forbid(monkeypatch, p)
    _settled(p, "runtime", "unavailable" if timeout else "off")


def test_legacy_paper_still_refuses_before_observation(monkeypatch):
    p = _harness(monkeypatch, paper=True)
    p.initialize()
    _pause(p)
    p.runtime = replace(p.runtime, settle_only=False)
    before = p.risk._store.load()
    assert _run(p).reasons == ("PILOT_FACTS_INCOMPLETE",)
    assert p.risk._store.load() == before


def test_healthy_pause_keeps_gap_closed_and_does_not_consume_smoke(monkeypatch, pilot):
    p = pilot
    _pause(p)
    with monkeypatch.context() as patch:
        _forbid(patch, p)
        for _ in range(7):
            _tick(p, 300)
            assert _settled(p).reconciliation.orders == "matched"
            state = p.risk.read_state()
            assert state.watermark == p.ib.now and not state.review_required
    _resume(p)
    _call(p, 1, smoke=True)


def test_missed_observations_still_require_review(pilot):
    _pause(pilot)
    _tick(pilot, 1201)
    assert "PILOT_RECONCILIATION_REQUIRED" in _run(pilot).reasons
    assert pilot.risk.read_state().review_required
    _next(pilot)
    assert _run(pilot).reasons == (REVIEW,)


def _ordinary(p):
    p.quote = replace(p.quote, ask=10, bid=9.99, trade_price=10)
    _call(p, 1, smoke=True)
    _fill_buy(p)
    _call(p, 1)
    assert p.ib.writes[-1][1].totalQuantity == 9
    _working(p)


@pytest.mark.parametrize("fill", [False, True])
def test_working_order_drains_then_rolls_once(monkeypatch, pilot, fill):
    p = pilot
    _ordinary(p)
    _pause(p)
    with monkeypatch.context() as patch:
        _forbid(patch, p)
        _tick(p, 301)
        assert _settled(p).unresolved == 1 and not _requests(p)
        if fill:
            _fill_buy(p)
        else:
            _closed(p)
        p.runtime = replace(p.runtime, _working={})
        _tick(p, 300)
        [proof] = _settled(p).settlements
        assert proof.status == ("Filled" if fill else "Cancelled")
        assert not p.risk.read_state().pending
        assert not _settled(p).settlements
        shares = 10 if fill else 1
        assert p.risk.read_state().filled_turnover_usd == shares * 10
        trades = "".join(_trade(p, f"fill-{n}", price=10) for n in range(shares))
        _next(p, _report(p, trades=trades, cash=str(1000 - 10 * shares), shares=shares))
        assert len(_settled(p).close_proofs) == 1
        assert p.risk.read_state().trade_date == NEXT
        assert not _settled(p).close_proofs
        assert not p.risk.read_state().review_required
    _resume(p)
    _tick(p, 300)
    plan = replace(p.plan, orders=(), targets={}, frozen_targets={}, rebalance=False)
    p.runtime = replace(p.runtime, plan=lambda *_: plan)
    assert _call(p, 0).decision.settle_only is None


def test_owner_cancellation_of_first_share_settles_but_cannot_prove_a_smoke_retry(monkeypatch, pilot):
    p = pilot
    _call(p, 1, smoke=True)
    _pause(p)
    _forbid(monkeypatch, p)
    _closed(p)
    assert _settled(p).settlements[0].status == "Cancelled"
    assert not p.risk.read_state().pending and not _requests(p)
    _resume(p)
    assert _run(p).reasons == ("PILOT_SMOKE_REVIEW",)
    _next(p)
    assert _run(p).status == "completed"
    assert _run(p).reasons == ("PILOT_SMOKE_REVIEW",)


def test_expiry_after_last_slot_cannot_replace_terminal_proof(monkeypatch, pilot):
    p = pilot
    _ordinary(p)
    _pause(p)
    _forbid(monkeypatch, p)
    assert _settled(p).unresolved == 1
    _closed(p)
    _next(p)
    assert _run(p).reasons == (REVIEW,)
    assert p.risk.read_state().pending and p.risk.read_state().trade_date == DAY


@pytest.mark.parametrize("after", [False, True])
def test_interrupt_and_replay_never_release_twice(monkeypatch, pilot, after):
    p = pilot
    _call(p, 1, smoke=True)
    _fill_buy(p)
    _pause(p)
    _forbid(monkeypatch, p)
    settle = settlement._run

    def crash(*args):
        if after:
            settle(*args)
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(settlement, "_run", crash)
        with pytest.raises(SystemExit):
            _run(p)
    assert bool(p.risk.read_state().pending) is not after
    p.runtime = replace(p.runtime, _working={})
    assert len(_settled(p).settlements) == int(not after)
    journal = p.risk.session.read_state()
    assert not _settled(p).settlements
    assert journal == p.risk.session.read_state()
    assert not p.risk.read_state().pending and p.risk.read_state().filled_turnover_usd == 50


def test_real_permit_reenable_during_read_waits_for_next_call(monkeypatch, pilot):
    p = pilot
    monkeypatch.setattr(status, "_STOPS", {})
    d = _wiring(p, STOP_OBJECT=PERMIT + "." + p.ns.gateway_session).deployment
    store = GcsPilotCapStateStore(d.namespace.stop_object)
    raw = dict(schema_version=f"pilot-{d.mode}-permit.v1", enabled=False, stop_revision=1)
    assert store.compare_and_set(json.dumps(raw), 0)
    read = status.permit_reader(d, p.runtime.now)
    p.runtime = replace(p.runtime, settle_only=True, **{d.mode + "_permit": read})
    positions = p.ib.reqPositions

    def enable():
        p.ib.reqPositions = positions
        raw.update(enabled=True, stop_revision=2)
        assert store.compare_and_set(json.dumps(raw), store.load()[1])
        return positions()

    p.ib.reqPositions = enable
    with monkeypatch.context() as patch:
        _forbid(patch, p)
        _settled(p)
    _call(p, 1, smoke=True)


def test_lost_answer_cannot_release_on_an_empty_book(monkeypatch, pilot):
    p = pilot
    place = p.ib.placeOrder

    def lose(*args):
        place(*args)
        raise TimeoutError()

    p.ib.placeOrder = lose
    assert _run(p).status == "unknown"
    _pause(p)
    _forbid(monkeypatch, p)
    [item] = p.risk.read_state().pending
    assert "PILOT_RECONCILIATION_REQUIRED" in _run(p).reasons
    assert p.risk.read_state().pending == (item,)
    assert p.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "UNKNOWN"
    _closed(p)
    assert _settled(p).settlements[0].status == "Cancelled"
    assert not p.risk.read_state().pending


def test_interruption_between_resolution_and_release_keeps_writer_fenced(monkeypatch, pilot):
    p = pilot
    _call(p, 1, smoke=True)
    _fill_buy(p)
    _pause(p)
    _forbid(monkeypatch, p)
    original = AccountSubmissionSession._resolve_pilot_unknown

    def interrupt(*args):
        original(*args)
        raise SystemExit

    monkeypatch.setattr(AccountSubmissionSession, "_resolve_pilot_unknown", interrupt)
    with pytest.raises(SystemExit):
        _run(p)
    journal = p.risk.session.read_state()
    assert len(journal["attempts"]) == 1
    assert p.risk.read_state().pending
    _assert_lease_refuses(p, lambda: _run(p))
    assert p.risk.session.read_state() == journal


def _status(monkeypatch, p):
    s = _service(monkeypatch, p)
    monkeypatch.setattr(ops, "_utc_now", lambda: p.ib.now)
    for pin, name in (("CAP", "pilot-live-cap.v1"), ("LIMITS", "pilot-execution-limits.v1")):
        monkeypatch.setenv(PREFIX + pin + "_SHA256", sha256(p.docs[name].encode()).hexdigest())
    monkeypatch.setenv(PREFIX + "MAX_OBSERVATION_GAP_SECONDS", "1200")
    s.read.side_effect = lambda uri: p.docs[uri.rsplit("/", 1)[1]].encode()
    return s


def test_status_replays_the_fills_and_allows_only_the_approved_pnl_tolerance(monkeypatch, pilot):
    p = pilot
    _call(p, 1, smoke=True)
    _fill_buy(p)
    _pause(p)
    _settled(p)
    s = _status(monkeypatch, p)

    def result():
        return s.post().json["fields"]["broker_reconciliation"]["value"]

    assert result() == "exact"
    p.ib.values["NetLiquidation"].value = "999.99"
    assert result() == "exact"
    p.ib.values["NetLiquidation"].value = "999.98"
    assert result() == "mismatch"
    p.ib.values["NetLiquidation"].value = "1000"
    p.ib.values["TotalCashValue"].value = "950.01"
    assert result() == "mismatch"
    p.ib.values["TotalCashValue"].value = "950"
    p.ib.positions = [Position(p.ns.account_id, Stock("QLD", "SMART", "USD"), 2, 50)]
    assert result() == "mismatch"
    p.ib.executions = []
    assert result() == "unknown"
    s.blocked.assert_not_called()


def test_status_missing_evidence_is_unknown_even_with_no_orders(monkeypatch, pilot):
    s = _status(monkeypatch, pilot)
    assert s.post().json["fields"]["broker_reconciliation"] == dict(
        value="exact", sampled_at=NOW.isoformat(), reason=None,
    )
    pilot.ib.values.pop("TotalCashValue")
    fields = s.post().json["fields"]
    assert fields["broker_reconciliation"]["value"] == "unknown"
    assert fields["working_orders"]["value"] == 0
    s.blocked.assert_not_called()
