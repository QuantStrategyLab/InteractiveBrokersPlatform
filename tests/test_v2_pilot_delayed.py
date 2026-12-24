"""Offline decoder, admission and exact pricing boundaries for delayed quotes."""

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal as D
from importlib.metadata import version
from itertools import product
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard
from quant_platform_kit.risk.broker_heartbeat import evaluate_broker_heartbeat
from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError, PilotQuote

from interactive_brokers_platform.application import v2_pilot_delayed as delayed
from interactive_brokers_platform.application import v2_pilot_quotes as quotes
from interactive_brokers_platform.application.v2_pilot_bound_guard import _BoundGuard
from interactive_brokers_platform.application.v2_pilot_market import read_pilot_market
from interactive_brokers_platform.application.v2_pilot_pricing import limit_price
from interactive_brokers_platform.application.v2_pilot_quotes import QuoteEvidence, build_quote_reader
from tests.test_v2_pilot_config import BINDING, LIMITS, NOW, config
from tests.test_v2_pilot_plan import _plan, _snapshot
from tests.test_v2_pilot_quotes import BOOK, HOOKS, Session, T

PINS = dict(allowed_quote_sources=["delayed"], max_quote_age_seconds=1200, max_limit_deviation_bps=125)
APPROVED = config(data=LIMITS | PINS | dict(calendar_version=version("pandas_market_calendars"))).limits
TICKS = [("marketDataType", BOOK, 3), ("priceSizeTick", BOOK, 66, 49.99, 1),
         ("priceSizeTick", BOOK, 67, 50., 1), ("tickString", BOOK, 88, str(T - 910))]


@pytest.mark.parametrize("mode", ["paper", "live"])
def test_single_source_and_all_pin_combinations(mode):
    sources = [[], ["feed"], ["delayed"], ["feed", "delayed"], ["other"], ["delayed", "delayed"]]
    kwargs = {} if mode == "paper" else dict(accounts={BINDING.account_key: "U000000"})
    for source, spread, skew, age, deviation in product(sources, [9, 10, 11], [1, 2, 3], [10, 11, 1200], [5, 50, 125]):
        data = LIMITS | dict(allowed_quote_sources=source, max_half_spread_bps=spread,
                             max_clock_skew_seconds=skew, max_quote_age_seconds=age,
                             max_limit_deviation_bps=deviation)
        valid = (spread == 10 and skew == 2 and (
            (source == ["feed"] and age == 10)
            or (source == ["delayed"] and age == 1200 and deviation == 125)
        ))
        try:
            config(data=data, mode=mode, **kwargs)
        except PilotLimitError:
            assert not valid, (source, spread, skew, age, deviation)
        else:
            assert valid, (source, spread, skew, age, deviation)


@pytest.fixture
def ib(monkeypatch):
    session = Session()
    session.events = list(TICKS)
    clock = Mock(wraps=datetime)
    clock.now.return_value = NOW
    monkeypatch.setattr(delayed, "datetime", clock)
    yield session
    session.client.reqTickByTickData.assert_not_called()
    session.client.cancelTickByTickData.assert_not_called()
    session.client.cancelMktData.assert_called_once_with(BOOK)
    assert session.original == tuple(getattr(session.wrapper, name) for name in HOOKS)
    assert len(session.errorEvent) == session.original_listeners


def _reader(ib, evidence=None):
    return build_quote_reader(ib, limits=APPROVED, source="delayed", evidence=evidence)


def _market(ib, read, now=NOW):
    return read_pilot_market(ib, limits=APPROVED, read_quote=read, utc_now=lambda: now, monotonic=lambda: 0.)


def test_slow_opening_and_placeholder_prices_stay_healthy(ib, monkeypatch):
    evidence = QuoteEvidence()
    ib.RequestTimeout, clock = 60, [0.0]
    monkeypatch.setattr(quotes.time, "monotonic", lambda: clock[0])

    def decode(*, timeout):
        clock[0], wrapper = 45.0, ib.wrapper
        wrapper.marketDataType(BOOK, 3)
        for tick, value in ((72, float("inf")), (75, -1.0), (76, 1.7976931348623157e308), (66, 49.99), (67, 50.0)):
            wrapper.priceSizeTick(BOOK, tick, value, 1)
        wrapper.tickString(BOOK, 88, str(T - 910))
        return True

    ib.waitOnUpdate = decode
    with _reader(ib, evidence) as read:
        assert read("QLD").ask == 50
        assert evidence.latency_ms == 45_000 and evidence.report({})["open_ms"] == 45_000
        assert evaluate_broker_heartbeat([evidence.heartbeat(NOW)], now=NOW, required_sources=["market_data"]).healthy


def test_real_decoder_ignores_10167_and_keeps_quiet_book(ib):
    evidence = QuoteEvidence()
    foreign = ib.wrapper.startTicker(999, ib.contract, "Last")

    def decode(*, timeout):
        interpret = ib.sdk.client.decoder.interpret
        ib.errorEvent.emit(BOOK, 10167, "delayed", None)
        interpret(["58", "1", "999", "4"])
        interpret(["1", "1", "999", "67", "77", "1", "0"])
        interpret(["1", "1", str(BOOK), "66", "49.99", "1", "0"])
        interpret(["58", "1", str(BOOK), "3"])
        interpret(["46", "1", str(BOOK), "88", str(T - 910)])
        interpret(["1", "1", str(BOOK), "67", "50", "1", "0"])
        return True

    ib.waitOnUpdate = decode
    with _reader(ib, evidence) as read:
        ib.reqMarketDataType.assert_called_once_with(3)
        ib.client.reqMktData.assert_called_once_with(BOOK, ib.contract, "", False, False, [])
        assert (foreign.marketDataType, foreign.ask) == (4, 77)
        assert evidence.error_codes == [10167]
        quote = read("QLD")
        assert (quote.source, quote.market_data_type, quote.bid, quote.ask) == ("delayed", 3, D("49.99"), 50)
        assert quote.event_time == NOW - timedelta(seconds=900)
        assert quote.trade_time == NOW - timedelta(seconds=910)
        end = NOW + timedelta(seconds=300)
        delayed.datetime.now.return_value = end
        assert read("QLD") == quote
        assert evaluate_broker_heartbeat([evidence.heartbeat(end)], now=end, required_sources=["market_data"]).healthy
        # The latest possible broker time is the returned whole second plus one.
        ib.reqCurrentTime.return_value = end - timedelta(seconds=1)
        assert _market(ib, read, end).allowed
        ib.reqCurrentTime.return_value = end
        assert _market(ib, read, end).reason == "PILOT_QUOTE_TIME"
    assert evidence.heartbeat(end)["status"] == "failed"
    with pytest.raises(PilotLimitError):
        read("QLD")


@pytest.mark.parametrize("missing", range(4))
def test_each_callback_required_on_own_id(ib, missing):
    method, _, *fields = ib.events.pop(missing)
    ib.events.append((method, 999, *fields))
    with pytest.raises(PilotLimitError, match="UNAVAILABLE"), _reader(ib):
        pytest.fail("incomplete capture")


@pytest.mark.parametrize("bad", [
    ("marketDataType", BOOK, 1), ("marketDataType", BOOK, 4), ("marketDataType", BOOK, 3.0),
    ("priceSizeTick", BOOK, 66, float("nan"), 1), ("priceSizeTick", BOOK, 67, float("inf"), 1),
    ("tickString", BOOK, 88, "unknown"),
])
def test_bad_callback_latches(ib, bad):
    ib.events.insert(0, bad)
    with pytest.raises(PilotLimitError, match="UNAVAILABLE"), _reader(ib):
        pytest.fail("invalid capture")


@pytest.mark.parametrize("tick,value", [(66, 0), (67, -1)])
def test_non_positive_price_not_ready(ib, tick, value):
    ib.events.append(("priceSizeTick", BOOK, tick, value, 1))
    with pytest.raises(PilotLimitError, match="UNAVAILABLE"), _reader(ib):
        pytest.fail("nonpositive book")


@pytest.mark.parametrize("code", [1100, 1101, 1300, 2103, 2105, 2157, 10197, 354])
def test_stream_loss_latches(ib, code):
    with _reader(ib) as read:
        ib.errorEvent.emit(-1, code, "lost", None)
        ib.errorEvent.emit(-1, 1102, "restored", None)
        with pytest.raises(PilotLimitError):
            read("QLD")


def test_crossed_book_and_last_trade_rechecked_without_retiming_book(ib):
    with _reader(ib) as read:
        ib.wrapper.priceSizeTick(BOOK, 66, 50.01, 1)
        assert _market(ib, read).reason == "PILOT_QUOTE_PRICE"
        delayed.datetime.now.return_value = NOW + timedelta(seconds=2)
        ib.wrapper.priceSizeTick(BOOK, 67, 50.02, 1)
        assert _market(ib, read).allowed
        delayed.datetime.now.return_value = NOW + timedelta(seconds=3)
        ib.wrapper.tickString(BOOK, 88, str(T - 1801))
        assert read("QLD").event_time == NOW - timedelta(seconds=898)
        assert _market(ib, read).reason == "PILOT_QUOTE_TIME"  # pre-open trade
        ib.wrapper.tickString(BOOK, 88, str(T + 1))
        assert _market(ib, read).reason == "PILOT_QUOTE_TIME"


def test_trade_age_inclusive_and_frozen_recheck(ib):
    now = NOW + timedelta(hours=1)
    delayed.datetime.now.return_value = ib.reqCurrentTime.return_value = now
    ib.events[-1] = ("tickString", BOOK, 88, str(int(now.timestamp()) - 2699))
    with _reader(ib) as read:
        elapsed = [0.]
        result = read_pilot_market(ib, limits=APPROVED, read_quote=read, utc_now=lambda: now, monotonic=lambda: elapsed[0])
        assert result.allowed
        elapsed[0] = .001
        assert result.recheck(now + timedelta(milliseconds=1)) == "PILOT_QUOTE_TIME"
        with pytest.raises(PilotLimitError, match="QUOTE_TIME"):
            result.recheck_quotes(now + timedelta(milliseconds=1), read)


@pytest.mark.parametrize("limits,boundary", [(config().limits, 5), (APPROVED, 1195)])
@pytest.mark.parametrize("micros", [-1, 0, 1])
def test_reserve_leaves_five_seconds(monkeypatch, limits, boundary, micros):
    age = timedelta(seconds=boundary, microseconds=micros)
    guard = object.__new__(_BoundGuard)
    guard._limits, guard._now = limits, lambda: NOW
    facts = SimpleNamespace(exposure=SimpleNamespace(quotes={"QLD": SimpleNamespace(as_of=NOW - age)}))
    reserve = Mock(side_effect=RuntimeError("reached reservation"))
    monkeypatch.setattr(PilotReservationGuard, "reserve_order", reserve)
    if limits.allowed_quote_sources == {"feed"}:
        assert (age > timedelta(seconds=float(limits.max_quote_age_seconds / 2))) == (micros > 0)
    if micros > 0:
        with pytest.raises(PilotCapRejected, match="PILOT_QUOTE_TIME"):
            guard.reserve_order(None, facts=facts)
        reserve.assert_not_called()
    else:
        with pytest.raises(RuntimeError, match="reached reservation"):
            guard.reserve_order(None, facts=facts)


def test_cent_rounding_sell_target_and_cap_use_buy_limit():
    quote = PilotQuote("QLD", D("19.98"), D("19.99"), "USD", "delayed", NOW)
    assert limit_price(quote) == D("20.19") and limit_price(quote, "sell") == D("19.78")
    snapshot = _snapshot(holdings={"QLD": D(9)}, quotes={"QLD": quote})
    plan = _plan({"QLD": .1}, limits=APPROVED, snapshot=snapshot)
    [sell] = plan.orders
    assert (sell.side, sell.quantity, sell.limit_price) == ("sell", 4, 19.78)
    snapshot = _snapshot(holdings={"QLD": D(8)}, quotes={"QLD": quote})
    assert _plan({"QLD": .1}, limits=APPROVED, snapshot=snapshot).orders[0].quantity == 4


def test_reject_mismatched_approval_before_subscribing():
    session = Session()
    for source, limits in (("feed", APPROVED), ("delayed", config().limits),
                           ("delayed", replace(APPROVED, max_limit_deviation_bps=D(50)))):
        with pytest.raises(PilotLimitError, match="APPROVAL"):
            with build_quote_reader(session, source=source, limits=limits):
                pytest.fail("source mismatch")
    session.qualifyContracts.assert_not_called()


def test_type_rechecked_and_downgrade_after_open_latches(ib):
    with _reader(ib) as read:
        result = _market(ib, lambda symbol: replace(read(symbol), market_data_type=1))
        assert result.reason == "PILOT_QUOTE_NOT_LIVE"
        ib.wrapper.marketDataType(BOOK, 1)
        ib.wrapper.marketDataType(BOOK, 3)
        with pytest.raises(PilotLimitError, match="UNAVAILABLE"):
            read("QLD")


def test_no_shrink_if_buffer_takes_buy_over_cash():
    quote = PilotQuote("QLD", D("19.98"), D("19.99"), "USD", "delayed", NOW)
    snapshot = _snapshot(available="80", quotes={"QLD": quote})
    assert not _plan({"QLD": .1}, limits=APPROVED, snapshot=snapshot).orders
    enough = replace(snapshot, available_settled_cash_usd=D("80.76"))
    [order] = _plan({"QLD": .1}, limits=APPROVED, snapshot=enough).orders
    assert (order.side, order.quantity, order.limit_price) == ("buy", 4, 20.19)
