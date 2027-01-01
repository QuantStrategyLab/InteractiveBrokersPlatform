"""Synthetic streaming quotes through observation, registration, roll and full pilot cycles."""

from dataclasses import asdict, replace
from datetime import datetime, timedelta
from decimal import Decimal as D
import json
from unittest.mock import Mock

import pytest

from interactive_brokers_platform.application import v2_pilot_delayed as delayed
from interactive_brokers_platform.application.v2_pilot_observe import build_observe_runtime
from interactive_brokers_platform.application.v2_pilot_registration import register
from interactive_brokers_platform.entrypoints.v2_pilot_observe import run_pilot_observe
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests import pilot_live_support as support
from tests import test_v2_pilot_month_start as month
from tests.test_v2_pilot_day_roll import NEXT, _harness, _next, _saved
from tests.test_v2_pilot_delayed import PINS
from tests.test_v2_pilot_facts import DAY
from tests.test_v2_pilot_flex import SECRETS, _session, _xml
from tests.test_v2_pilot_observe import _wired
from tests.test_v2_pilot_per_call import _configure
from tests.test_v2_pilot_quotes import _attach_streams
from tests.test_v2_pilot_registration import approve
from tests.test_v2_pilot_requote import _tick

OPEN_QUOTES = support.PilotRuntime.open_quotes
FULL = dict(GLDM=33.46, QLD=6.23, QNDX=8.91, SCHD=38.11, SHY=68.11, SPYM=15.64, IEF=90., XLK=180.)
SIMPLE = FULL | dict(GLDM=400., SHY=67.41)


def _approve(p):
    name = "pilot-execution-limits.v1"
    p.docs[name] = json.dumps(json.loads(p.docs[name]) | PINS)
    p.runtime = replace(p.runtime, quote_source="delayed")
    if approval := p.runtime.paper_approval:
        p.runtime = replace(p.runtime, paper_approval=replace(approval, limits=p.runtime.approved().limits))


def _streams(monkeypatch, p, prices, stream=None):
    _approve(p)
    monkeypatch.setattr(support.PilotRuntime, "open_quotes", OPEN_QUOTES)
    clock = Mock(wraps=datetime)
    clock.now.side_effect = lambda tz: p.ib.now
    monkeypatch.setattr(delayed, "datetime", clock)
    monkeypatch.setattr("interactive_brokers_platform.application.v2_pilot_runtime.wait_for_pacing",
                        Mock(side_effect=AssertionError("pacing")))
    ib = p.ib
    stream = stream or _attach_streams(p)
    stream.client.getReqId.side_effect = iter(range(100, 3000))
    active = {}

    def subscribe(req, contract, generic, snapshot, regulatory, options):
        assert (generic, snapshot, regulatory, options) == ("", False, False, [])
        active[req] = contract.symbol

    def update(*, timeout):
        assert set(active.values()) == set(prices) and len(active) == len(prices)
        for req, symbol in active.items():
            ask = prices[symbol]
            ib.wrapper.marketDataType(req, 3)
            ib.wrapper.priceSizeTick(req, 66, round(ask - .01, 2), 1)
            ib.wrapper.priceSizeTick(req, 67, ask, 1)
            ib.wrapper.tickString(req, 88, str(int(ib.now.timestamp()) - 909))
        return True

    def heartbeats():
        gateway, _, vps = p.heartbeats
        return gateway, p.runtime.quote_evidence.heartbeat(ib.now), vps

    p.runtime = replace(p.runtime, read_heartbeats=heartbeats)
    ib.waitOnUpdate = update
    ib.client.reqTickByTickData.side_effect = AssertionError("tick-by-tick")
    ib.client.reqMktData.side_effect = subscribe
    ib.client.cancelMktData.side_effect = active.pop
    return active


@pytest.mark.parametrize("keys_available", [False, True])
def test_paper_observe_delayed_stream(monkeypatch, keys_available):
    p = support.Harness(monkeypatch, paper=True, streaming=True)
    _approve(p)
    wiring, stream = _wired(p)
    active = _streams(monkeypatch, p, {"QLD": 50.}, stream)
    p.initialize()
    _session(monkeypatch, p.runtime.read_flex().content, _xml().encode())
    runtime = build_observe_runtime(wiring, now=p.runtime.now, environ=SECRETS, monotonic=p.runtime.monotonic)
    before = dict(p.objects)
    if not keys_available:
        runtime = replace(runtime, read_order_keys=Mock(side_effect=TimeoutError))
    report = run_pilot_observe(runtime)
    assert before == p.objects and not p.ib.writes and not active
    data = report["quotes"]
    assert (data["source"], data["market_data_type"], data["delay_seconds"]) == ("delayed", 3, 900)
    if not keys_available:
        assert report["reasons"] == ["PILOT_ORDER_KEYS_UNAVAILABLE"] and not data["streams"]
        return
    assert report["status"] == "observed", report["reasons"]
    book = data["streams"]["QLD"]
    assert book["bid_ask_type"] == book["trade_type"] == 3
    assert datetime.fromisoformat(book["sampled_at"]) == p.ib.now - timedelta(seconds=900)
    assert datetime.fromisoformat(book["last_callback_at"]) == p.ib.now


@pytest.mark.parametrize("paper", [True, False])
def test_capture_register_then_roll(monkeypatch, paper):
    p = _harness(monkeypatch, paper)
    active = _streams(monkeypatch, p, {"QLD": 50.})
    before = dict(p.objects)
    approve(p)
    assert before == p.objects and not active
    result = register(p.runtime)
    assert result.status == "completed", result.reasons
    assert _saved(p)[0].baseline.trade_date == DAY
    _next(p)
    entry = run_pilot_rehearsal if paper else support.run_pilot_live
    result = entry(signal_date=DAY, runtime=p.runtime)
    assert result.status == "completed", result.reasons
    assert _saved(p)[0].baseline.trade_date == NEXT
    assert not p.ib.writes and not active
    assert p.ib.client.reqMktData.call_count == p.ib.client.cancelMktData.call_count >= 3


def _check_month_order(p, prices, receipt, step):
    evidence = receipt.evidence
    assert evidence.quote_age_seconds == 900
    assert evidence.smoke == (step == 0)
    contract, order = p.ib.writes[-1]
    if step == 0:
        assert order.totalQuantity == 1
    assert D(str(order.lmtPrice)) == (D(str(prices[contract.symbol])) * D("1.01")).quantize(D(".01"), rounding="ROUND_CEILING")
    month._limits(p, prices, receipt)


@pytest.mark.parametrize("paper", [True, False])
@pytest.mark.parametrize("simple", [False, True])
def test_monthly_book_spends_buffered_cash_through_last_settlement(monkeypatch, paper, simple):
    prices = (SIMPLE if simple else FULL).copy()
    if simple:
        month._close_limit(monkeypatch)

    def configure(p, weights):
        p.active_streams = _streams(monkeypatch, p, prices)
        _configure(p, weights)

    monkeypatch.setattr(month, "_configure", configure)
    p = month._month(monkeypatch, paper, prices)
    for step in range(12):
        if step:
            _tick(p, 300)
        receipt = month._run(p)
        assert receipt.status == "completed", (step, receipt.reasons)
        assert not p.active_streams
        evidence = receipt.evidence
        decision = asdict(evidence.decision)
        assert (decision["quote_source"], decision["market_data_type"], decision["delay_seconds"]) == ("delayed", 3, 900)
        if not evidence.submitted:
            assert evidence.reconciliation.orders == "settled"
            break
        _check_month_order(p, prices, receipt, step)
        month._fill(p)
    _assert_month_settled(p, simple)


def _assert_month_settled(p, simple):
    expected = dict(QLD=144, SCHD=10, SHY=10) if simple else dict(GLDM=10, QLD=50, QNDX=10, SCHD=10, SHY=10, SPYM=10)
    assert {r.contract.symbol: r.position for r in p.ib.positions} == expected
    assert 25 <= D(p.ib.values["SettledCash"].value) < 28
    assert not p.risk.read_state().pending
    assert len({o.orderRef for _, o in p.ib.writes}) == len(p.ib.writes)
    assert all(call.args == (3,) for call in p.ib.reqMarketDataType.call_args_list)


def _walk(seed):
    from random import Random

    rng = Random(seed)
    prices = [40.]
    for _ in range(19):
        prices.append(round(prices[-1] + rng.gauss(0, .44), 2))
    return prices


def _lag_pilot(monkeypatch, paper, prices):
    p = support.Harness(monkeypatch, paper=paper, streaming=True, smoke_complete=True)
    name = "pilot-execution-limits.v1"
    limits = json.loads(p.docs[name])
    limits.update(max_positions=2, max_daily_turnover_usd="500", max_order_notional_usd="300")
    limits["allowed_symbols"].append("QNDX")
    limits["execution_universe"]["QNDX"] = dict(signal_symbol="QQQ", con_id=124, primary_exchange="TEST")
    for key in ("max_position_usd_by_symbol", "nominal_caps", "product_leverage_factors"):
        limits[key]["QNDX"] = limits[key]["QLD"]
    p.docs[name] = json.dumps(limits)
    p.runtime = replace(p.runtime, max_observation_gap=timedelta(seconds=420))
    _streams(monkeypatch, p, prices)
    _configure(p, {"QLD": .25, "QQQ": .1})
    return p


def _cross_or_rest(p, current):
    from tests.test_v2_pilot_per_call import _fill_buy
    from tests.test_v2_pilot_requote import _working

    contract, order = p.ib.writes[-1]
    price = current[contract.symbol]
    assert order.action == "BUY"
    if price > order.lmtPrice:
        _working(p)
        return False
    # Let the mock exchange execute at the current ask. Keep the submitted limit intact.
    _fill_buy(p)
    for row in p.ib.executions:
        if row.execution.orderRef == order.orderRef:
            row.execution.price = price
            row.execution.time = p.ib.now
    p.ib.positions[-1] = p.ib.positions[-1]._replace(avgCost=price)
    cash = D(1000) - sum(D(str(e.execution.price)) for e in p.ib.executions)
    assert cash >= 2
    for tag in ("SettledCash", "TotalCashValue"):
        p.ib.values[tag].value = str(cash)
    return True


def _lag_call(p, step, walks, prices):
    # One sample per five minutes. Cancellation calls run one second after the threshold.
    at = support.NOW + timedelta(seconds=300 * step + int(step in (1, 4, 7, 10, 12)))
    _tick(p, (at - p.ib.now).total_seconds())
    prices.update({s: path[step] for s, path in walks.items()})
    current = {s: path[step + 3] for s, path in walks.items()}
    if p.ib.active:
        _cross_or_rest(p, current)
    nav = D(p.ib.values["TotalCashValue"].value) + sum(
        row.position * D(str(current[row.contract.symbol])) for row in p.ib.positions
    )
    p.ib.values["NetLiquidation"].value = str(nav)
    p.ib.values["UnrealizedPnL"].value = str(nav - 1000)
    entry = run_pilot_rehearsal if p.runtime.paper_permit else support.run_pilot_live
    receipt = entry(signal_date=DAY, runtime=p.runtime)
    _check_lag_health(p, receipt, step)
    if step != 10:
        _process_lag_order(p, receipt.evidence, current, step)


def _check_lag_health(p, receipt, step):
    state = p.risk.read_state()
    assert not state.daily_latched_at and not state.max_loss_latched_at and not state.review_required
    assert len(state.pending) <= 1
    if step == 10:
        assert receipt.reasons == ("PILOT_REQUOTE_LIMIT",) and len(p.ib.cancels) == 3
        assert p.ib.active and len(state.pending) == 1
        return
    assert receipt.status == "completed", (step, receipt.reasons)


def _process_lag_order(p, evidence, current, step):
    from tests.test_v2_pilot_requote import _closed

    state = p.risk.read_state()
    if evidence.cancel_calls:
        assert evidence.alerts == ("PILOT_REQUOTE_PENDING",)
        assert p.ib.cancels[-1].orderRef == state.pending[0].attempt_id
        _closed(p)
    elif evidence.submitted:
        assert len(state.pending) == 1 and state.pending[0].order.notional_bound <= D(p.ib.values["SettledCash"].value) - 3
        assert _cross_or_rest(p, current) == (step == 14)
    else:
        assert evidence.reconciliation.orders == "settled" and not state.pending


@pytest.mark.parametrize("paper", [True, False])
def test_lagged_walk_requotes_and_symbol_limit(monkeypatch, paper):
    walks = {"QLD": _walk(4700), "QNDX": _walk(10)}
    prices = {s: path[0] for s, path in walks.items()}
    p = _lag_pilot(monkeypatch, paper, prices)
    for step in range(16):
        _lag_call(p, step, walks, prices)
    _check_lag_attempts(p)
    assert {row.contract.symbol: row.position for row in p.ib.positions} == {"QLD": 5, "QNDX": 2}
    assert not p.risk.read_state().pending
    assert p.risk.read_state().filled_turnover_usd == D("292.04")
    assert D(p.ib.values["SettledCash"].value) == D("707.96")


def _check_lag_attempts(p):
    assert [(c.symbol, o.lmtPrice) for c, o in p.ib.writes] == [
        ("QLD", 40.4), ("QLD", 41.46), ("QLD", 42.6), ("QLD", 43.07),
        ("QNDX", 38.12), ("QNDX", 39.35),
    ]
    assert len({o.orderRef for _, o in p.ib.writes}) == len(p.risk.session.read_state()["attempts"]) == 6
    assert [o.orderRef for o in p.ib.cancels] == [p.ib.writes[i][1].orderRef for i in (0, 1, 2, 4)]
    [marker] = [k for k in p.objects if k.endswith("/requote-limit.json")]
    assert marker.endswith("/qld/requote-limit.json")


@pytest.mark.parametrize("paper", [True, False])
def test_final_smoke_recheck_uses_latest_buffered_buy(monkeypatch, paper):
    p = support.Harness(monkeypatch, paper=paper, streaming=True)
    active = _streams(monkeypatch, p, {"QLD": 40.})
    _configure(p, {"QLD": .1})

    def move_at_qualification():
        for req in active:
            p.ib.wrapper.priceSizeTick(req, 67, 40.01, 1)

    p.ib.on_qualify = move_at_qualification
    entry = run_pilot_rehearsal if paper else support.run_pilot_live
    result = entry(signal_date=DAY, runtime=p.runtime)
    assert result.reasons == ("PILOT_QUOTE_CHANGED",)
    assert not p.ib.writes and not p.risk.read_state().pending


@pytest.mark.parametrize("paper", [True, False])
def test_buffered_sell_through_final_recheck(monkeypatch, paper):
    from functools import partial
    from ib_insync import Position, Stock

    p = support.Harness(monkeypatch, paper=paper, streaming=True, smoke_complete=True)
    _streams(monkeypatch, p, {"QLD": 19.99})
    stock = Stock("QLD", "SMART", "USD", conId=123, primaryExchange="TEST")
    p.ib.positions = [Position(p.ns.account_id, stock, 8, 20)]
    p.ib.values["TotalCashValue"].value = p.ib.values["SettledCash"].value = "840"
    p.seed_baseline = partial(p.seed_baseline, positions={"QLD": 8}, cash_usd=D(840))
    _configure(p, {"QLD": .1})
    entry = run_pilot_rehearsal if paper else support.run_pilot_live
    result = entry(signal_date=DAY, runtime=p.runtime)
    assert result.status == "completed" and result.evidence.decision.final_check_completed, result.reasons
    [(_, order)] = p.ib.writes
    assert (order.action, order.totalQuantity, order.lmtPrice) == ("SELL", 4, 19.78)


def test_renewal_block_reports_delayed_policy_without_claiming_callbacks(monkeypatch):
    from interactive_brokers_platform.entrypoints import v2_pilot_observe_route as route

    p = support.Harness(monkeypatch, paper=True, streaming=True)
    _approve(p)
    wiring, _ = _wired(p)
    runtime = build_observe_runtime(wiring, now=p.runtime.now, environ=SECRETS)
    p.ib.disconnect = Mock()
    main = Mock(IB_CLIENT_ID=1)
    monkeypatch.setattr(route, "require_client_id", Mock())
    monkeypatch.setattr(route, "connect_broker", Mock(return_value=wiring.broker_session))
    monkeypatch.setattr(route, "build_observe_runtime", Mock(return_value=runtime))
    monkeypatch.setattr(route, "pending_renewal", Mock(return_value=True))
    monkeypatch.setattr(route, "build_registration_runtime", Mock(return_value=p.runtime))
    monkeypatch.setattr(route, "register", Mock(return_value=Mock(status="blocked", reasons=("REVIEW",))))
    report = route._observe(main, wiring.deployment)
    assert report["status"] == "blocked"
    assert report["quotes"] == dict(source="delayed", market_data_type=3, delay_seconds=900, open_ms=None,
                                    qualified=[], error_codes=[], streams={})
    p.ib.client.reqMktData.assert_not_called()
