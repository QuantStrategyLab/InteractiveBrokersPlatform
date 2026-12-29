"""Offline PAPER observation using real Flex parsing, pinned quotes and pilot checkpoints."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

from ib_insync import TickAttribBidAsk
import pytest
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common._account_run_lease import AccountRunLease
from quant_platform_kit.common.execution_state import ExecutionMarkerStore, submission_binding_digest
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard
from quant_platform_kit.common.strategy_release import StrategyReleaseIdentity
from quant_platform_kit.risk.broker_heartbeat import evaluate_broker_heartbeat

from interactive_brokers_platform.application import v2_paper_autonomous_route, v2_pilot_quotes, v2_pilot_status
from interactive_brokers_platform.application.v2_pilot_assembly import build_pilot_runtime
from interactive_brokers_platform.application.v2_pilot_config import PilotRuntimeConfig
from interactive_brokers_platform.application.v2_pilot_coverage import TradeConfirmations
from interactive_brokers_platform.application.v2_pilot_facts import _ET
from interactive_brokers_platform.application.v2_pilot_observe import build_observe_runtime, preview_plan
from interactive_brokers_platform.application.v2_pilot_runtime import _require_pilot_mode, _require_pilot_wiring
from interactive_brokers_platform.application.v2_pilot_signal_state import advance
from interactive_brokers_platform.application.v2_pilot_wiring import connect_broker
from interactive_brokers_platform.application.v2_pilot_wiring_config import PREFIX, PilotWiringError
from interactive_brokers_platform.entrypoints.v2_pilot_observe import run_pilot_observe
from tests.pilot_live_support import Harness, initial_signal
from tests.test_v2_pilot_config import ACCOUNT, NOW
from tests.test_v2_pilot_day_roll import _next, _pilot, _report
from tests.test_v2_pilot_facts import fill, trade
from tests.test_v2_pilot_flex import ROW, SECRETS, _session, _xml
from tests.test_v2_pilot_plan import LIMITS
from tests.test_v2_pilot_quotes import BID, BOOK, LAST, TRADE, TYPES, _attach_streams
from tests.test_v2_pilot_signals import OPEN, SIGNAL, _book, _candidate, _history
from tests.test_v2_pilot_status import _wiring


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(v2_pilot_quotes, "_last_request", {})
    monkeypatch.setattr(v2_pilot_status, "_SOURCES", {})
    monkeypatch.setattr(v2_paper_autonomous_route, "_utc_now", lambda: NOW)


def _wired(p, readonly=True):
    stream = _attach_streams(p)
    port = 4002 if p.runtime.control_env is None else 4001
    stream.client.port = port
    session = connect_broker(lambda *_a, **_kw: p.ib, host="synthetic", port=port,
                             client_id=1, timeout=2, readonly=readonly)
    wiring = replace(_wiring(p, SIGNAL_STATE=p.ns.signal_state), broker_session=session)
    return wiring, stream


@pytest.mark.parametrize("paper", [True, False])
def test_runtime_from_protected_inputs(monkeypatch, paper):
    p = Harness(monkeypatch, paper=paper, streaming=True)
    wiring, stream = _wired(p, readonly=False)
    if not paper:
        monkeypatch.setenv("RUNTIME_CONTROL_CONFIG_READ_TOKEN", "synthetic")
    env = {**SECRETS, PREFIX + ("PAPER_ENABLED" if paper else "LIVE_ENABLED"): "true"}
    release = StrategyReleaseIdentity("synthetic", "a"*64, "test", "b"*64, "c"*64, "d"*64, "e"*64, "2026-12-07")
    runtime = build_pilot_runtime(wiring, now=p.runtime.now, strategy_release=release, environ=env)
    _require_pilot_wiring(runtime, runtime.namespace, runtime.guard)
    _require_pilot_mode(runtime, runtime.namespace, runtime.guard, runtime.approved())
    assert runtime.connection_digest == submission_binding_digest(
        dict(host="synthetic", port=4002 if paper else 4001, client_id=1)
    )
    assert runtime.release["strategy_release"] == release.to_dict()
    assert runtime.release["attestation_state"] == "self_attested"
    assert runtime.control_env == (None if paper else env)
    assert runtime.ib is runtime.read_identity().broker is p.ib
    assert runtime.plan.__self__ is runtime.build_scaling_reader.__self__
    assert not evaluate_broker_heartbeat(runtime.read_heartbeats(), now=NOW,
                                         required_sources=runtime.guard.required_heartbeat_sources).healthy
    with runtime.open_quotes(runtime.approved().limits) as read:
        assert read("QLD").ask == 50
        assert evaluate_broker_heartbeat(runtime.read_heartbeats(), now=NOW,
                                         required_sources=runtime.guard.required_heartbeat_sources).healthy
        stream.errorEvent.emit(-1, 1101, "synthetic", None)
        assert cast(dict, runtime.read_heartbeats()[1])["status"] == "failed"
    assert cast(dict, runtime.read_heartbeats()[1])["status"] == "failed"
    monkeypatch.setattr(p.ib, "reqCurrentTime", lambda: None)
    assert cast(dict, runtime.read_heartbeats()[0])["status"] == "failed"
    with pytest.raises(PilotWiringError, match="readonly_paper_required"):
        build_observe_runtime(wiring, now=p.runtime.now, environ=env)


def _runtime(monkeypatch, *, roll=False, confirmations=None, missing=None):
    p = _pilot(monkeypatch, paper=True)
    if roll:
        _next(p)
    wiring, stream = _wired(p)
    xml = confirmations or _xml()
    if roll:
        xml = xml.replace("20261208", "20261209").replace("20261207", "20261208")
        stamp = int(p.ib.now.timestamp())
        stream.events = [*TYPES, (*BID[:2], stamp, *BID[3:]), (*TRADE[:3], f"50;1;{stamp*1000};1;50;true")]
    activity = p.runtime.read_flex().content
    if missing:
        activity = activity.replace(missing + b' status="Final"', missing + b' status="Preliminary"')
    _session(monkeypatch, activity, xml.encode())
    runtime = build_observe_runtime(wiring, now=p.runtime.now, environ=SECRETS, monotonic=p.runtime.monotonic)
    return runtime, p, stream


@pytest.mark.parametrize("roll", [True, False])
def test_observe_cannot_write_and_projects_once(monkeypatch, roll):
    runtime, p, stream = _runtime(monkeypatch, roll=roll)
    if not roll:
        p.ib.paper_ledger()
    for name in ("ib", "broker", "read_identity", "placeOrder", "guard", "writer_identity", "lease_state",
                 "acquire_claim", "reserve", "compare_and_set", "recover", "session", "save", "paper_permit"):
        assert not hasattr(runtime, name)
        with pytest.raises(AttributeError):
            getattr(runtime, name)()
    with pytest.raises(TypeError):
        run_pilot_observe(cast(Any, p.runtime))
    writes = Mock(side_effect=AssertionError("unexpected write"))
    for obj, method in ((ExecutionMarkerStore, "claim_marker"),
                        (p.ib, "placeOrder"), (AccountRunLease, "acquire"), (p.objects, "create_text"),
                        (p.objects, "write_text_if_version"), (PilotReservationGuard, "recover"),
                        (PilotReservationGuard, "reserve_order"), (GcsPilotCapStateStore, "compare_and_set")):
        monkeypatch.setattr(obj, method, writes)
    before = dict(p.objects)
    report = run_pilot_observe(runtime)
    writes.assert_not_called()
    assert before == p.objects and not p.ib.writes
    assert report["status"] == "observed", report
    assert report["book"] == dict(
        working_orders=0, working_orders_reason=None,
        pilot_working_orders=0, pilot_working_orders_reason=None,
        pending_reservations=0, pending_reservations_reason=None,
    )
    gap = report["coverage"]["flex_gap"]
    assert gap["passed"] and gap["rows"] == 0
    assert report["coverage"]["gateway"]["passed"]
    assert report["plan"]["orders"] == [] and report["plan"]["rebalance"] is False
    assert len(report["roll"]["sessions"]) == int(roll)
    if roll:
        assert report["roll"]["sessions"][0]["day_start_nav_usd"] == "1000"
    quotes = report["quotes"]
    assert quotes["qualified"] == ["QLD"] and not quotes["error_codes"]
    evidence = quotes["streams"]["QLD"]
    assert evidence["trade_type"] == evidence["bid_ask_type"] == 1
    assert evidence["sampled_at"] == evidence["last_callback_at"] and evidence["trade_time"]
    assert ACCOUNT not in json.dumps(report) and "synthetic-private" not in json.dumps(report)
    stream.check_cleanup()


def test_working_orders_count_account_and_matched_subset_before_refusal(monkeypatch):
    runtime, p, stream = _runtime(monkeypatch)
    p.ib.active = [trade("BUY"), trade("SELL")]
    p.ib.cached = [p.ib.active[0]]
    orders = Mock(wraps=p.ib.reqAllOpenOrders)
    monkeypatch.setattr(p.ib, "reqAllOpenOrders", orders)
    keys = Mock(return_value={(21, 1, 7): "private-pilot-key"})
    journal = Mock(wraps=runtime.read_journal)
    report = run_pilot_observe(replace(runtime, read_order_keys=keys, read_journal=journal))
    assert report["status"] == "blocked" and report["reasons"] == ["PILOT_FACTS_INCOMPLETE"]
    assert report["roll"] is report["plan"] is None
    assert report["book"] == dict(
        working_orders=2, working_orders_reason=None,
        pilot_working_orders=1, pilot_working_orders_reason=None,
        pending_reservations=None, pending_reservations_reason="NOT_READ",
    )
    assert orders.call_count == 2 and not p.ib.writes
    keys.assert_called_once_with()
    journal.assert_not_called()
    stream.check_cleanup()


@pytest.mark.parametrize("failed", [True, False])
def test_pending_count_comes_from_guard_state(monkeypatch, failed):
    runtime, p, stream = _runtime(monkeypatch)
    # An unsettled reservation lives in the guard state even when the journal lists none.
    state = Mock(return_value=SimpleNamespace(pending=("cancelled-unsettled", "working")))
    if failed:
        state.side_effect = TimeoutError(ACCOUNT)
    report = run_pilot_observe(replace(runtime, read_cap=state))
    state.assert_called_once_with()
    assert report["status"] == "blocked" and report["reasons"] == ["PILOT_ROLL_PREVIEW_FAILED"]
    assert report["roll"] is report["plan"] is None
    assert report["book"] == dict(
        working_orders=0, working_orders_reason=None,
        pilot_working_orders=0, pilot_working_orders_reason=None,
        pending_reservations=None if failed else 2,
        pending_reservations_reason="PILOT_STATE_UNAVAILABLE" if failed else None,
    )
    assert ACCOUNT not in json.dumps(report) and not p.ib.writes
    stream.check_cleanup()


@pytest.mark.parametrize("failure", ["keys", "first", "confirmation"])
def test_failed_book_sources_never_report_zero(monkeypatch, failure):
    runtime, p, _ = _runtime(monkeypatch)
    error = TimeoutError(ACCOUNT)
    if failure == "keys":
        runtime = replace(runtime, read_order_keys=Mock(side_effect=error))
    else:
        orders = Mock(side_effect=[error] if failure == "first" else [[], error])
        monkeypatch.setattr(p.ib, "reqAllOpenOrders", orders)
    report = run_pilot_observe(runtime)
    assert report["book"] == dict(
        working_orders=None, working_orders_reason="NOT_READ" if failure == "keys" else "BROKER_BOOK_UNAVAILABLE",
        pilot_working_orders=None,
        pilot_working_orders_reason="PILOT_ORDER_KEYS_UNAVAILABLE" if failure == "keys" else "BROKER_BOOK_UNAVAILABLE",
        pending_reservations=None, pending_reservations_reason="NOT_READ",
    )
    assert report["status"] == "blocked" and ACCOUNT not in json.dumps(report) and not p.ib.writes


@pytest.mark.parametrize("missing,xml,reason", [
    (b"FlexStatement", None, "ACTIVITY_NOT_FINAL_FlexStatement"),
    (b"StmtFunds", None, "ACTIVITY_NOT_FINAL_StmtFunds"),
    (None, _xml().replace('status="Final"', 'status="Preliminary"'), "TRADE_CONFIRMATION_NOT_FINAL"),
    (None, _xml().replace("20261208;094500", "20261207;235900"), "TRADE_CONFIRMATION_GAP"),
    (None, _xml(ROW), "EXECUTION_SINCE_CUTOFF"),
])
def test_coverage_refusal_retains_quote_evidence(monkeypatch, missing, xml, reason):
    runtime, p, stream = _runtime(monkeypatch, missing=missing, confirmations=xml)
    result = run_pilot_observe(runtime)
    gap = result["coverage"]["flex_gap"]
    assert gap["passed"] is False and gap["reason"] == reason
    assert result["coverage"]["gateway"]["reason"] == "NOT_CHECKED"
    assert result["status"] == "blocked" and result["plan"] is None
    assert result["quotes"]["streams"]["QLD"]["trade_type"] == 1
    assert not p.ib.writes
    stream.check_cleanup()


@pytest.mark.parametrize("fault", [BOOK, LAST, 1101, "pacing", "contract"])
def test_capture_failures_do_not_lose_coverage(monkeypatch, fault):
    runtime, p, stream = _runtime(monkeypatch)
    if fault in (BOOK, LAST):
        stream.events.remove(("marketDataType", fault, 1))
    elif fault == 1101:
        p.ib.on_qualify = lambda: stream.errorEvent.emit(-1, 1101, "private", None)
    elif fault == "contract":
        p.ib.on_qualify = lambda: setattr(p.ib.confirmed_contract, "conId", 999)
    else:
        v2_pilot_quotes._pace(123)
    result = run_pilot_observe(runtime)
    assert result["coverage"]["flex_gap"]["passed"] and not p.ib.writes
    assert result["coverage"]["gateway"]["reason"] == "NOT_CHECKED"
    assert result["status"] == "blocked" and result["plan"] is None
    if fault in (BOOK, LAST):
        evidence = result["quotes"]["streams"]["QLD"]
        assert evidence["bid_ask_type" if fault == BOOK else "trade_type"] is None
        assert evidence["trade_type" if fault == BOOK else "bid_ask_type"] == 1
    elif fault == 1101:
        assert result["quotes"]["error_codes"] == [1101] and "private" not in json.dumps(result)
    else:
        assert result["reasons"] == ["PILOT_QUOTE_" + str(fault).upper()]
        stream.client.reqTickByTickData.assert_not_called()


@pytest.mark.parametrize("reason", ["EXECUTION_SINCE_CUTOFF", "PILOT_FACTS_INCOMPLETE"])
def test_gateway_failure_keeps_flex_gap_result(monkeypatch, reason):
    runtime, p, stream = _runtime(monkeypatch)
    if reason == "EXECUTION_SINCE_CUTOFF":
        p.ib.executions = [fill()]
    else:
        monkeypatch.setattr(p.ib, "reqExecutions", Mock(side_effect=TimeoutError(ACCOUNT)))
    result = run_pilot_observe(runtime)
    assert result["coverage"]["flex_gap"]["passed"]
    gateway = result["coverage"]["gateway"]
    assert not gateway["passed"] and gateway["reason"] == reason
    assert result["reasons"] == [reason] and ACCOUNT not in json.dumps(result)
    assert not p.ib.writes and result["plan"] is None
    stream.check_cleanup()


def test_callback_during_account_read_does_not_replace_planner_sample(monkeypatch):
    runtime, p, stream = _runtime(monkeypatch)
    positions = p.ib.reqPositions

    def next_tick():
        stream.wrapper.tickByTickBidAsk(BOOK, BID[2] + 1, *BID[3:7], TickAttribBidAsk())
        return positions()

    monkeypatch.setattr(p.ib, "reqPositions", next_tick)
    result = run_pilot_observe(runtime)
    assert result["status"] == "observed"
    quote = result["quotes"]["streams"]["QLD"]
    assert quote["sampled_at"] == (NOW - timedelta(seconds=2)).isoformat()
    assert quote["last_callback_at"] == (NOW - timedelta(seconds=1)).isoformat()
    stream.check_cleanup()


def test_missing_baseline_keeps_evidence_without_bootstrap(monkeypatch):
    runtime, p, stream = _runtime(monkeypatch)
    result = run_pilot_observe(replace(runtime, read_baseline=lambda: None))
    assert result["coverage"]["flex_gap"]["passed"] and result["coverage"]["gateway"]["passed"]
    assert result["reasons"] == ["PILOT_BASELINE_MISSING"]
    assert result["book"] == dict(
        working_orders=0, working_orders_reason=None,
        pilot_working_orders=None, pilot_working_orders_reason="NOT_READ",
        pending_reservations=None, pending_reservations_reason="NOT_READ",
    )
    assert result["roll"] is None and result["plan"] is None and not p.ib.writes
    stream.check_cleanup()


def test_month_open_projects_real_weights_and_limit_intents(monkeypatch):
    _history(monkeypatch)
    state = advance(initial_signal(SIGNAL, 50000), _candidate(OPEN.date(), 50000), ending_equity_usd=50000)
    cap = replace(LIMITS.cap_record, signed_at=OPEN - timedelta(days=1))
    config = PilotRuntimeConfig(ACCOUNT, replace(LIMITS, cap_record=cap))
    snapshot = _book(50000, 100, cash=50000)
    quotes = {k: replace(q, bid=Decimal("99.99")) for k, q in snapshot.risk.exposure.quotes.items()}
    plan = preview_plan(config, replace(snapshot, risk=replace(snapshot.risk, exposure=replace(
        snapshot.risk.exposure, quotes=quotes))), state)
    assert plan["rebalance"] and plan["valid"] and plan["orders"] and not plan["reasons"]
    assert all(order["symbol"] in plan["targets"] and order["quantity"] > 0
               and order["limit_price"] == 100 and order["order_type"] == "limit" for order in plan["orders"])
    assert ACCOUNT not in json.dumps(plan)


def test_month_open_report_rolls_then_plans_without_submission(monkeypatch):
    runtime, p, stream = _runtime(monkeypatch)
    saved = runtime.read_baseline()
    assert saved
    previous = OPEN - timedelta(days=1)
    old = replace(saved.baseline, trade_date=SIGNAL, pilot_start=SIGNAL,
                  observed_at=previous.astimezone(_ET), flex_through=SIGNAL - timedelta(days=3))
    state = replace(runtime.read_cap(), trade_date=SIGNAL, watermark=previous)
    p.ib.now = OPEN
    epoch = int(OPEN.timestamp())
    stream.events = [*TYPES, (*BID[:2], epoch, 9.999, 10, *BID[5:]),
                     (*TRADE[:3], f"10;1;{epoch*1000};1;10;true")]
    flex = _report(p)
    activity = flex.content.replace(b"20261206", b"20261129").replace(b"20261208", b"20261130")
    limits = replace(LIMITS, cap_record=replace(LIMITS.cap_record, signed_at=previous))

    @contextmanager
    def market(evidence):
        # Give the multi-symbol planner the synthetic stream's price for each approved ETF.
        with runtime.open_market(evidence) as measured:
            quotes = {k: replace(measured.quotes["QLD"], symbol=k) for k in limits.allowed_symbols}
            yield replace(measured, quotes=quotes)

    month_open = replace(
        runtime, config=replace(runtime.config, limits=limits), read_baseline=lambda: replace(saved, baseline=old),
        read_cap=lambda: state, read_signal=lambda: initial_signal(SIGNAL), open_market=market,
        read_flex=lambda: replace(flex, content=activity),
        read_trade_confirmations=lambda start, end: TradeConfirmations(ACCOUNT, start, end, ()),
    )
    _history(monkeypatch)
    writes = Mock(side_effect=AssertionError("unexpected write"))
    monkeypatch.setattr(GcsPilotCapStateStore, "compare_and_set", writes)
    monkeypatch.setattr(ExecutionMarkerStore, "claim_marker", writes)
    monkeypatch.setattr(PilotReservationGuard, "reserve_order", writes)
    result = run_pilot_observe(month_open)
    assert result["status"] == "observed", result["reasons"]
    assert result["roll"]["sessions"][0]["trade_date"] == OPEN.date().isoformat()
    assert result["plan"]["rebalance"] and result["plan"]["signal_date"] == SIGNAL.isoformat()
    assert len(result["plan"]["orders"]) == 6 and not p.ib.writes
    writes.assert_not_called()
    stream.check_cleanup()
