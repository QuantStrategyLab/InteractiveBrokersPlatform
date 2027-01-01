"""Month-start execution with the protected signal adapter and synthetic eight-ETF books."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from quant_platform_kit.common._pilot_observation_marker import not_submitted
from quant_platform_kit.portfolio_book import weights
from quant_platform_kit.risk.pilot_live_cap import parse_pilot_cap_record

from interactive_brokers_platform.application import v2_pilot_quotes as quotes
from interactive_brokers_platform.application import v2_pilot_signals as signals
from interactive_brokers_platform.application.v2_pilot_signal_state import advance
from interactive_brokers_platform.entrypoints.v2_pilot_live import run_pilot_live
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests import pilot_live_support as support
from tests.test_v2_pilot_config import TABLE
from tests.test_v2_pilot_dispatch_budget import _instrument, _budget
from tests.test_v2_pilot_opportunities import _at_permit
from tests.test_v2_pilot_per_call import _claims, _configure, _fill_buy
from tests.test_v2_pilot_quotes import _attach_streams
from tests.test_v2_pilot_requote import _tick
from tests.test_v2_pilot_signals import OPEN, SIGNAL, _history

PRICES = dict(GLDM=68.20, SPYM=79.62, QNDX=22.73, QLD=77.10, SCHD=34.19, XLK=168.27, IEF=90.95, SHY=81.11)
CAPS = dict(GLDM=900, IEF=600, QLD=1000, QNDX=700, SCHD=800, SHY=2000, SPYM=600, XLK=600)


def _approvals(monkeypatch):
    dates = dict(signed_at="2026-11-30T00:00:00Z", valid_until="2026-12-09T00:00:00Z")
    cap = json.loads(support.CAP) | dates
    cap["steps"][0]["max_capital"] = "2000"
    monkeypatch.setattr(support, "CAP", json.dumps(cap))
    limits = support.LIMITS | dates | dict(
        cap_record_digest=parse_pilot_cap_record(support.CAP).digest, initial_nav_usd="2000",
        allowed_symbols=list(PRICES), max_positions=8, max_daily_turnover_usd="2000",
        max_order_notional_usd="600", total_effective_exposure_cap=1.5,
        cash_reserve_usd="20", fee_buffer_usd="5", no_trade_band_bps=25,
        execution_universe={s: dict(signal_symbol=t, con_id=123 + i, primary_exchange="TEST")
                            for i, (t, s) in enumerate(TABLE.items())},
        max_position_usd_by_symbol={s: str(limit) for s, limit in CAPS.items()},
        nominal_caps={s: limit / 2000 for s, limit in CAPS.items()},
        product_leverage_factors={s: 2 if s == "QLD" else 1 for s in PRICES},
    )
    monkeypatch.setattr(support, "LIMITS", limits)


def _close_limit(monkeypatch):
    """These order steps need prices at which one cent changes the book, and the larger simplified purchases."""
    monkeypatch.setattr(signals, "FULL_BOOK_DISTANCE", 10)
    monkeypatch.setattr(weights, "SIMPLIFIED_EXPOSURE", 1)


def _month(monkeypatch, paper, prices):
    _approvals(monkeypatch)
    _history(monkeypatch)
    prior = replace(support.PRIOR, pilot_start=OPEN.date(), trade_date=OPEN.date(), day_start_nav_usd=D(2000),
                    cash_usd=D(2000), observed_at=OPEN - timedelta(seconds=5), flex_through=SIGNAL)
    state = advance(support.initial_signal(SIGNAL, 2000.), prior, ending_equity_usd=2000.)
    return _session(monkeypatch, paper, prices, OPEN, prior, state)


def _session(monkeypatch, paper, prices, now, prior, state):
    monkeypatch.setattr(support, "initial_signal", lambda: state)
    monkeypatch.setattr(support, "PRIOR", prior)
    monkeypatch.setattr(support, "DAY", now.date())
    monkeypatch.setattr(support, "NOW", now)
    monkeypatch.setattr(support.TradingIB, "now", now)
    p = support.Harness(monkeypatch, paper=paper)
    for tag in ("NetLiquidation", "TotalCashValue", "SettledCash"):
        p.ib.values[tag].value = "2000"
    report = p.runtime.read_flex()
    if now == OPEN:
        report = replace(report, content=report.content.replace(b"20261206", b"20261129").replace(b"20261207", b"20261130"))
    p.runtime = replace(p.runtime, read_flex=lambda: report, max_observation_gap=timedelta(seconds=420))
    _tick(p, 0)

    def read(symbol):
        ask = prices[symbol]
        return replace(p.quote, symbol=symbol, ask=ask, bid=round(ask - .01, 2), trade_price=None, trade_time=None)

    monkeypatch.setattr(support.PilotRuntime, "open_quotes", lambda *_: nullcontext(read))
    _configure(p, {})
    provider = signals.PilotSignals(p.ns.signal_state, "c" * 64, p.tier, TABLE, p.runtime.now)
    p.runtime = replace(p.runtime, plan=provider.plan, build_scaling_reader=provider.build_scaling_reader)
    return p


def _run(p):
    entry = run_pilot_rehearsal if p.runtime.paper_permit else run_pilot_live
    return entry(signal_date=SIGNAL, runtime=p.runtime)


def _fill(p):
    _fill_buy(p)
    for row in p.ib.executions:
        if row.execution.time.date() != OPEN.date():
            row.execution.time = p.ib.now
    cash = D(2000) - sum(D(str(r.execution.price)) for r in p.ib.executions)
    for tag in ("TotalCashValue", "SettledCash"):
        p.ib.values[tag].value = str(cash)


@pytest.mark.parametrize("paper", [True, False])
@pytest.mark.parametrize("when", ["final", "permit", "after_fill", "outside_batch"])
def test_spym_cent_switches_to_fallback(monkeypatch, paper, when):
    _close_limit(monkeypatch)
    prices = PRICES.copy()
    p = _month(monkeypatch, paper, prices)
    if when == "after_fill":
        assert _run(p).evidence.smoke
        assert p.ib.writes[0][0].symbol == "GLDM"
        _fill(p)
    claims = _claims(p)
    if when == "permit":
        _at_permit(monkeypatch, lambda: prices.update(SPYM=79.63))
    elif when == "final":
        p.ib.on_qualify = lambda: prices.update(SPYM=79.63)
    else:
        def capture(runtime, limits, live=None):
            if live:
                assert ("QLD" not in live) if when == "outside_batch" else ("GLDM" in live)
                prices["SPYM"] = 79.63
            return nullcontext(lambda s: replace(p.quote, symbol=s, ask=prices[s], bid=round(prices[s] - .01, 2)))
        # QLD must genuinely be outside the four live contracts in this scenario.
        if when == "outside_batch":
            monkeypatch.setattr("interactive_brokers_platform.application.v2_pilot_live_factory.live_batch",
                                lambda *_: ("GLDM", "IEF", "SPYM", "SHY"))
        monkeypatch.setattr(support.PilotRuntime, "open_quotes", capture)
    receipt = _run(p)
    assert len(p.ib.writes) == int(when == "after_fill") and not p.risk.read_state().pending
    if when == "after_fill":
        assert receipt.status == "completed" and receipt.evidence.reconciliation.orders == "settled"
    else:
        assert receipt.reasons == ("PILOT_QUOTE_CHANGED",)
    if when not in ("permit", "final"):
        assert _claims(p) == claims and receipt.evidence.reserved == 0
    else:
        assert receipt.evidence.rejected == 1


@pytest.mark.parametrize("paper", [True, False])
def test_unsent_child_survives_allocation_switch(monkeypatch, paper):
    _close_limit(monkeypatch)
    prices = PRICES | {"GLDM": 68.25}
    p = _month(monkeypatch, paper, prices)
    assert _run(p).evidence.smoke
    [(contract, smoke)] = p.ib.writes
    assert (contract.symbol, smoke.totalQuantity) == ("QLD", 1)
    _fill(p)
    _tick(p, 300)
    p.ib.on_qualify = lambda: prices.update(GLDM=68.24)
    result = _run(p)
    assert result.reasons == ("PILOT_QUOTE_CHANGED",)
    assert len(p.ib.writes) == 1 and not p.risk.read_state().pending
    attempt = p.risk.session.read_state()["attempts"][result.evidence.orders[0].attempt_id]
    first = next(key for key in _claims(p) if key.endswith("/qld/1.json"))
    claim = json.loads(p.objects[first])["metadata"]
    assert claim["intent_id"] == attempt["intent_id"] and claim["quantity"] == 7 and not_submitted(attempt)
    for _ in range(12):
        _tick(p, 300)
        result = _run(p)
        assert result.status == "completed", result.reasons
        if not result.evidence.submitted:
            break
        _limits(p, prices, result)
        _fill(p)
    second = next(key for key in _claims(p) if key.endswith("/qld/2.json"))
    retry = json.loads(p.objects[second])["metadata"]
    assert retry["intent_id"] != claim["intent_id"] and retry["quantity"] == 3
    assert next(row.position for row in p.ib.positions if row.contract.symbol == "QLD") == 4
    assert D(p.ib.values["TotalCashValue"].value) == D("75.27") and not p.risk.read_state().pending


@pytest.mark.parametrize("paper", [True, False])
def test_smoke_ask_above_limit_refuses_and_retries_next_call(monkeypatch, paper):
    _close_limit(monkeypatch)
    prices = dict(GLDM=71.52, SPYM=86.05, QNDX=22.97, QLD=77.41, SCHD=34.19, XLK=168.57, IEF=90.72, SHY=81.05)
    p = _month(monkeypatch, paper, prices)
    p.ib.on_qualify = lambda: prices.update(QLD=77.42)
    result = _run(p)
    assert result.reasons == ("PILOT_QUOTE_CHANGED",) and result.evidence.rejected == 1
    assert not p.ib.writes and not p.ib.cancels and not p.risk.read_state().pending
    [attempt] = p.risk.session.read_state()["attempts"].values()
    assert not_submitted(attempt)
    first = next(key for key in _claims(p) if key.endswith("/qld/smoke.json"))
    assert json.loads(p.objects[first])["metadata"]["limit_price"] == 77.41
    _tick(p, 300)
    assert _run(p).evidence.smoke
    [(contract, order)] = p.ib.writes
    assert (contract.symbol, order.totalQuantity, order.lmtPrice) == ("QLD", 1, 77.42)
    assert any(key.endswith("/qld/smoke/2.json") for key in _claims(p))


class _Feed:
    def __init__(self, p, prices):
        self.p, self.prices = p, prices
        self.active, self.l1, self.peaks, self.waits = {}, {}, [], []
        self.pending = []
        stream = _attach_streams(p)
        stream.client.getReqId.side_effect = iter(range(100, 2000))
        stream.client.reqTickByTickData.side_effect = self.subscribe
        stream.client.reqMktData.side_effect = self.subscribe_l1
        stream.client.cancelTickByTickData.side_effect = self.active.pop
        stream.client.cancelMktData.side_effect = self.l1.pop
        p.ib.reqMarketDataType.side_effect = self.start
        p.ib.waitOnUpdate = self.update
        self.place = p.ib.placeOrder
        p.ib.placeOrder = self.write
        p.runtime = replace(p.runtime, sleep=self.wait)

    def wait(self, seconds):
        assert not self.active and not self.l1 and 0 < seconds <= 15
        self.waits.append(seconds)
        self.p.ib.now += timedelta(seconds=seconds)

    def start(self, kind):
        assert kind == 1 and not self.active and not self.l1
        self.peaks.append(0)

    def subscribe(self, req, contract, *_):
        self.active[req] = contract.symbol
        self.pending.append(req)
        self.peaks[-1] = max(self.peaks[-1], len(self.active))

    def subscribe_l1(self, req, contract, *_):
        self.l1[req] = contract.symbol
        self.pending.append(req)

    def tick(self):
        wrapper = self.p.ib.wrapper
        for req, symbol in self.active.items():
            ask = self.prices[symbol]
            wrapper.tickByTickBidAsk(req, int(self.p.ib.now.timestamp()), round(ask - .01, 2), ask, 1, 1, None)
        for req, symbol in self.l1.items():
            wrapper.priceSizeTick(req, 2, self.prices[symbol], 1)

    def update(self, *, timeout):
        assert 0 < timeout <= self.p.ib.RequestTimeout and self.pending
        for req in self.pending:
            self.p.ib.wrapper.marketDataType(req, 1)
        self.pending.clear()
        self.tick()
        return True

    def move(self, cents):
        for symbol in self.prices:
            self.prices[symbol] = round(self.prices[symbol] + cents / 100, 2)
        self.tick()

    def write(self, contract, order):
        assert contract.symbol in self.active.values() and len(self.l1) == 8
        assert self.p.runtime.quote_evidence.healthy() and self.p.runtime.quote_evidence.latency_ms == 0
        return self.place(contract, order)


def _limits(p, prices, receipt):
    state = p.risk.read_state()
    assert not state.review_required and not state.daily_latched_at and not state.max_loss_latched_at
    [pending] = state.pending
    assert pending.order.notional_bound <= 600
    assert state.filled_turnover_usd + pending.order.notional_bound <= 2000
    assert D(p.ib.values["SettledCash"].value) >= pending.order.notional_bound + 25
    values = {row.contract.symbol: row.position * D(str(prices[row.contract.symbol])) for row in p.ib.positions}
    order = pending.order
    values[order.symbol] = values.get(order.symbol, 0) + order.quantity * max(order.limit_price, D(str(prices[order.symbol])))
    assert all(v <= CAPS[s] for s, v in values.items())
    assert len(values) <= 8 and sum(values.values()) <= 2000
    assert sum(values.values()) + values.get("QLD", 0) <= 3000
    assert receipt.evidence.decision.final.capital_usd.result == "passed"


@pytest.mark.parametrize("paper", [True, False])
def test_month_start_eight_live_books_through_last_fill(monkeypatch, paper):
    opened = support.PilotRuntime.open_quotes
    prices = PRICES | dict(SPYM=79.59, QNDX=22.70)
    p = _month(monkeypatch, paper, prices)
    monkeypatch.setattr(support.PilotRuntime, "open_quotes", opened)
    monkeypatch.setattr(quotes, "_last_request", {})
    monkeypatch.setattr(quotes, "time", SimpleNamespace(monotonic=p.runtime.monotonic))
    feed = _Feed(p, prices)
    load, policy = Mock(wraps=signals.load_signal), Mock(wraps=signals.load_v2_policy)
    monkeypatch.setattr(signals, "load_signal", load)
    monkeypatch.setattr(signals, "load_v2_policy", policy)
    log = _instrument(monkeypatch, p)
    budgets = []
    for step in range(10):
        log.clear()
        if step:
            _tick(p, 285)
            feed.move(1)
        p.ib.on_qualify = lambda: feed.move(-1) if len(feed.l1) == 8 else None
        receipt = _run(p)
        assert receipt.status == "completed", (step, receipt.reasons)
        assert not feed.active and not feed.l1
        assert load.call_count == policy.call_count == step + 1
        if not receipt.evidence.submitted:
            break
        assert receipt.evidence.smoke == (step == 0)
        budgets.append(_budget(log))
        _limits(p, prices, receipt)
        _fill(p)
    print("PAPER" if paper else "LIVE", [(a.total(), b.total(), a["file"], b["file"]) for a, b in budgets])
    assert all(counts == budgets[1] for counts in budgets[2:])
    assert len(p.ib.writes) == 8
    assert feed.peaks == [4] * (2 * len(p.ib.writes) + 1)
    assert feed.waits == [15] * len(p.ib.writes)
    assert not p.risk.read_state().pending
    assert {row.contract.symbol: row.position for row in p.ib.positions} == {
        "GLDM": 5, "QLD": 4, "QNDX": 4, "SCHD": 11, "SHY": 8, "SPYM": 2,
    }
