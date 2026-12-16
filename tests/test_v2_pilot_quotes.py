"""Offline IB decoder, request isolation and negative market-data evidence."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from importlib.metadata import version
from unittest.mock import Mock, call

from ib_insync import IB, Stock, TickAttribLast
import pytest
from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError

from interactive_brokers_platform.application.v2_pilot_market import BrokerQuote, read_pilot_market
from interactive_brokers_platform.application import v2_pilot_quotes
from interactive_brokers_platform.application.v2_pilot_quotes import ContractPin, build_quote_reader
from tests.test_v2_pilot_config import NOW, config

BOOK, LAST = 71, 72
T = int(NOW.timestamp())
PIN = ContractPin(123, "TEST")
TYPES = [("marketDataType", BOOK, 1), ("marketDataType", LAST, 1)]
BID = ("tickByTickBidAsk", BOOK, T - 2, 49.99, 50, 1, 1, None)
TRADE = ("tickByTickAllLast", LAST, 1, T - 3, 50, 1, None, "TEST", "")
EVENTS = [*TYPES, BID, TRADE]
HOOKS = ("marketDataType", "tickByTickBidAsk", "tickByTickAllLast")


def _reader(ib):
    return build_quote_reader(ib, contracts={"QLD": PIN}, source="feed")


class Session:
    """The real decoder dispatches through this wrapper without a connection."""

    RequestTimeout = 2

    def __init__(self):
        self.sdk = IB()
        self.wrapper = self.sdk.wrapper
        self.wrapper.lastTime = NOW
        self.client = Mock()
        self.client.getReqId.side_effect = [BOOK, LAST]
        self.contract = Stock("QLD", "SMART", "USD", conId=123, primaryExchange="TEST")
        self.qualifyContracts = Mock(return_value=[self.contract])
        self.reqMarketDataType = Mock()
        self.reqCurrentTime = Mock(return_value=NOW)
        self.events = list(EVENTS)
        self.original = tuple(getattr(self.wrapper, name) for name in HOOKS)

    def waitOnUpdate(self, *, timeout):
        assert 0 < timeout <= self.RequestTimeout
        if not self.events:
            return False
        for method, *fields in self.events:
            getattr(self.wrapper, method)(*fields)
        self.events.clear()
        return True

    def check_cleanup(self):
        assert self.client.cancelTickByTickData.call_args_list == [call(LAST), call(BOOK)]
        assert self.original == tuple(getattr(self.wrapper, name) for name in HOOKS)


def test_decoder_uses_raw_seconds_for_each_stream_despite_local_times():
    ib = Session()
    ticker = ib.wrapper.startTicker(999, ib.contract, "Last")
    ticker.time = NOW
    ib.wrapper.tickByTickAllLast(999, 1, T - 80, 1, 1, TickAttribLast(), "TEST", "")
    assert ticker.tickByTicks[0].time == NOW

    def decode(*, timeout):
        interpret = ib.sdk.client.decoder.interpret
        interpret(["58", "1", str(BOOK), "1"])
        interpret(["58", "1", str(LAST), "1"])
        interpret(["99", str(LAST), "1", str(T - 3), "50", "1", "0", "TEST", ""])
        interpret(["99", str(BOOK), "3", str(T - 2), "49.99", "50", "1", "1", "0"])
        return True

    ib.waitOnUpdate = Mock(side_effect=decode)
    pins = {"QLD": PIN}
    reader = build_quote_reader(ib, contracts=pins, source="feed")
    pins.clear()
    assert reader("QLD") == BrokerQuote(
        "QLD", "USD", "STK", "feed", 1, Decimal("49.99"), Decimal(50),
        NOW - timedelta(seconds=2), Decimal(50), NOW - timedelta(seconds=3),
    )
    requested, = ib.qualifyContracts.call_args.args
    assert (requested.symbol, requested.exchange, requested.currency) == ("QLD", "SMART", "USD")
    ib.reqMarketDataType.assert_called_once_with(1)
    assert ib.client.reqTickByTickData.call_args_list == [
        call(BOOK, ib.contract, "BidAsk", 0, False), call(LAST, ib.contract, "Last", 0, False)
    ]
    assert all(c.args[1] is ib.contract for c in ib.client.reqTickByTickData.call_args_list)
    ib.check_cleanup()


@pytest.mark.parametrize("pins, source", [
    ({}, "feed"), ({"QLD": PIN}, ""), ({"QLD": PIN}, " feed"),
    ({"": PIN}, "feed"), ({"QLD": None}, "feed"),
    ({"QLD": ContractPin(0, "TEST")}, "feed"),
    ({"QLD": ContractPin(True, "TEST")}, "feed"),
    ({"QLD": ContractPin(123, " ")}, "feed"),
])
def test_approval_requires_pins_and_source(pins, source):
    with pytest.raises(PilotLimitError, match="APPROVAL"):
        build_quote_reader(Session(), contracts=pins, source=source)


@pytest.mark.parametrize("field, value", [
    ("symbol", "SHY"), ("currency", "HKD"), ("secType", "OPT"),
    ("conId", 124), ("conId", 123.0), ("conId", None),
    ("primaryExchange", "OTHER"), ("primaryExchange", ""),
])
def test_qualification_must_match_every_pin_field(field, value):
    ib = Session()
    setattr(ib.contract, field, value)
    with pytest.raises(PilotLimitError, match="CONTRACT"):
        _reader(ib)("QLD")
    ib.client.reqTickByTickData.assert_not_called()


@pytest.mark.parametrize("count", [0, 2])
def test_single_qualified_contract_required(count):
    ib = Session()
    ib.qualifyContracts.return_value = [ib.contract] * count
    with pytest.raises(ValueError):
        _reader(ib)("QLD")
    ib.client.reqTickByTickData.assert_not_called()


def test_unknown_symbol_never_qualifies():
    ib = Session()
    with pytest.raises(PilotLimitError, match="CONTRACT"):
        _reader(ib)("QQQ")
    ib.qualifyContracts.assert_not_called()


@pytest.mark.parametrize("events", [
    [], TYPES, [*TYPES, BID], [*TYPES, TRADE], [BID, TRADE],
    [TYPES[0], BID, TRADE], [TYPES[1], BID, TRADE],
    [("marketDataType", 999, 1), BID, TRADE],
    [BID, *EVENTS], [*TYPES, TRADE, (BID[0], LAST, *BID[2:])],
    [*TYPES, BID, (TRADE[0], BOOK, *TRADE[2:])],
    [*TYPES, (BID[0], BOOK, T), *EVENTS],
    [*TYPES, (TRADE[0], LAST, 1, T), *EVENTS],
])
def test_no_mixing_missing_unconfirmed_or_wrong_streams(events):
    ib = Session()
    ib.events = list(events)
    with pytest.raises(PilotLimitError, match="UNAVAILABLE"):
        _reader(ib)("QLD")
    ib.check_cleanup()


@pytest.mark.parametrize("stream", [BOOK, LAST])
@pytest.mark.parametrize("kind", [None, True, 1.0, 2, 3, 4])
def test_non_live_type_latches_even_after_complete_ticks(stream, kind):
    ib = Session()
    ib.events.extend([("marketDataType", stream, kind), ("marketDataType", stream, 1)])
    with pytest.raises(PilotLimitError, match="UNAVAILABLE"):
        _reader(ib)("QLD")
    ib.check_cleanup()


@pytest.mark.parametrize("event, position, value", [
    (BID, 2, None), (BID, 2, 0), (BID, 2, True), (BID, 2, T * 1000),
    (BID, 3, 0), (BID, 3, float("nan")), (BID, 3, 51), (BID, 4, None),
    (BID, 4, float("inf")), (TRADE, 2, 2), (TRADE, 2, True),
    (TRADE, 3, None), (TRADE, 3, -1), (TRADE, 3, float(T)),
    (TRADE, 4, None), (TRADE, 4, 0), (TRADE, 4, float("nan")),
])
def test_bad_tick_cannot_be_repaired_by_later_event(event, position, value):
    ib = Session()
    bad = (*event[:position], value, *event[position + 1:])
    ib.events = [*TYPES, bad, BID, TRADE]
    with pytest.raises(PilotLimitError):
        _reader(ib)("QLD")
    ib.check_cleanup()


def test_unrelated_callbacks_forwarded_and_old_requests_cannot_supply_next_quote():
    ib = Session()
    other = ib.wrapper.startTicker(999, Stock("XYZ"), "Last")
    ib.events.insert(0, ("marketDataType", 999, 3))
    reader = _reader(ib)
    assert reader("QLD").market_data_type == 1 and other.marketDataType == 3
    ib.client.getReqId.side_effect = [81, 82]
    ib.events = list(EVENTS)
    with pytest.raises(PilotLimitError):
        reader("QLD")


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan"), True])
def test_unbounded_wait_rejected(timeout):
    ib = Session()
    ib.RequestTimeout = timeout
    with pytest.raises(ValueError):
        _reader(ib)("QLD")
    ib.qualifyContracts.assert_not_called()


def test_late_update_does_not_extend_the_shared_deadline(monkeypatch):
    ib = Session()
    clock = Mock()
    clock.monotonic.side_effect = [0.0, 1.0, 2.1]
    monkeypatch.setattr(v2_pilot_quotes, "time", clock)
    with pytest.raises(PilotLimitError, match="UNAVAILABLE"):
        _reader(ib)("QLD")
    ib.check_cleanup()


@pytest.mark.parametrize("ids", [[1, 1], [-1, 2], [None, 3], [True, 2]])
def test_request_ids_must_be_distinct_and_valid(ids):
    ib = Session()
    ib.client.getReqId.side_effect = ids
    with pytest.raises(PilotLimitError):
        _reader(ib)("QLD")
    ib.client.reqTickByTickData.assert_not_called()


@pytest.mark.parametrize("hook", HOOKS)
def test_missing_hook_fails_before_subscription(hook):
    ib = Session()
    setattr(ib.wrapper, hook, None)
    with pytest.raises(PilotLimitError):
        _reader(ib)("QLD")
    ib.client.reqTickByTickData.assert_not_called()


@pytest.mark.parametrize("fault", ["subscribe", "wait", "cancel", "mutated"])
def test_failure_always_restores_hooks_and_cancels_both_requests(fault):
    ib = Session()
    if fault == "subscribe":
        ib.client.reqTickByTickData.side_effect = [None, RuntimeError()]
    elif fault == "wait":
        ib.waitOnUpdate = Mock(side_effect=RuntimeError())
    elif fault == "cancel":
        ib.client.cancelTickByTickData.side_effect = [RuntimeError(), None]
    else:
        ib.client.reqTickByTickData.side_effect = lambda *_: setattr(ib.contract, "conId", 2)
    with pytest.raises((RuntimeError, PilotLimitError)):
        _reader(ib)("QLD")
    ib.check_cleanup()


@pytest.mark.parametrize("stale", ["book", "trade", "neither"])
def test_market_gate_evaluates_both_raw_times(stale):
    ib = Session()
    if stale == "trade":
        ib.events[-1] = (*TRADE[:3], T - 20, *TRADE[4:])
    if stale == "book":
        ib.events[-2] = (*BID[:2], T - 20, *BID[3:])
    result = read_pilot_market(
        ib, limits=replace(config().limits, calendar_version=version("pandas_market_calendars")),
        read_quote=_reader(ib), utc_now=lambda: NOW, monotonic=lambda: 0,
    )
    if stale == "neither":
        assert result.quotes["QLD"].as_of == NOW - timedelta(seconds=2)
    else:
        assert not result.quotes and result.reason == "PILOT_QUOTE_TIME"
