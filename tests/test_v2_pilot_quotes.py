"""Offline IB decoder, request isolation and negative market-data evidence."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from functools import partial
from importlib.metadata import version
from unittest.mock import Mock, call

from ib_insync import IB, Position, Stock, TickAttribBidAsk, TickAttribLast
import pytest
from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError

from interactive_brokers_platform.application.v2_pilot_market import BrokerQuote, read_pilot_market
from interactive_brokers_platform.application import v2_pilot_quotes
from interactive_brokers_platform.application.v2_pilot_quotes import build_quote_reader
from tests.pilot_live_support import repeat_quotes
from tests.test_v2_pilot_config import NOW, config

BOOK, LAST = 71, 72
T = int(NOW.timestamp())
LIMITS = config().limits
TYPES = [("marketDataType", BOOK, 1), ("marketDataType", LAST, 1)]
BID = ("tickByTickBidAsk", BOOK, T - 2, 49.99, 50, 1, 1, None)
TRADE = ("tickString", LAST, 77, f"50;1;{(T - 3) * 1000};100;50;true")
EVENTS = [*TYPES, BID, TRADE]
HOOKS = ("marketDataType", "tickByTickBidAsk", "tickString", "priceSizeTick", "tickSize")


@pytest.fixture(autouse=True)
def isolate_pacing(monkeypatch):
    monkeypatch.setattr(v2_pilot_quotes, "_last_request", {})


def _reader(ib):
    return build_quote_reader(ib, limits=LIMITS, source="feed")


def _read(ib):
    with _reader(ib) as read:
        return read("QLD")


class Session:
    """The real decoder dispatches through this wrapper without a connection."""

    RequestTimeout = 2

    def __init__(self):
        self.sdk = IB()
        self.errorEvent = self.sdk.errorEvent
        # The SDK's default 1102 handler requests an account summary over the network.
        self.errorEvent.disconnect(self.sdk._onError)
        self.original_listeners = len(self.errorEvent)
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
        assert len(self.errorEvent) == self.original_listeners
        self.client.cancelTickByTickData.assert_called_once_with(BOOK)
        self.client.cancelMktData.assert_called_once_with(LAST)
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
        interpret(["46", "1", str(LAST), "77", f"50;1;{(T - 3) * 1000 + 123};100;50;true"])
        ib.wrapper.priceSizeTick(LAST, 4, 1000, 1)
        ib.wrapper.tickSize(LAST, 5, 1)
        interpret(["46", "1", str(LAST), "45", str(T)])
        interpret(["99", str(BOOK), "3", str(T - 2), "49.99", "50", "1", "1", "0"])
        return True

    ib.waitOnUpdate = Mock(side_effect=decode)
    assert _read(ib) == BrokerQuote(
        "QLD", "USD", "STK", "feed", 1, Decimal("49.99"), Decimal(50),
        NOW - timedelta(seconds=2), Decimal(50), NOW - timedelta(seconds=2.877),
    )
    requested, = ib.qualifyContracts.call_args.args
    assert (requested.symbol, requested.exchange, requested.currency) == ("QLD", "SMART", "USD")
    assert (requested.conId, requested.primaryExchange) == (123, "TEST")
    ib.reqMarketDataType.assert_called_once_with(1)
    ib.client.reqTickByTickData.assert_called_once_with(BOOK, ib.contract, "BidAsk", 0, False)
    ib.client.reqMktData.assert_called_once_with(LAST, ib.contract, "375", False, False, [])
    assert ib.client.reqMktData.call_args.args[1] is ib.client.reqTickByTickData.call_args.args[1] is ib.contract
    ib.check_cleanup()


@pytest.mark.parametrize("universe, source", [
    ({}, "feed"), (LIMITS.execution_universe, ""), (LIMITS.execution_universe, " feed"),
    (LIMITS.execution_universe, "other"), ({"": {}}, "feed"), ({"QLD": None}, "feed"),
    ({"QLD": dict(con_id=0, primary_exchange="TEST")}, "feed"),
    ({"QLD": dict(con_id=True, primary_exchange="TEST")}, "feed"),
    ({"QLD": dict(con_id=123, primary_exchange=" ")}, "feed"),
])
def test_approval_requires_pins_and_source(universe, source):
    with pytest.raises(PilotLimitError, match="APPROVAL"):
        with build_quote_reader(Session(), limits=replace(LIMITS, execution_universe=universe), source=source):
            pytest.fail("invalid approval accepted")


@pytest.mark.parametrize("field, value", [
    ("symbol", "SHY"), ("currency", "HKD"), ("secType", "OPT"),
    ("conId", 124), ("conId", 123.0), ("conId", None),
    ("primaryExchange", "OTHER"), ("primaryExchange", ""),
])
def test_qualification_must_match_every_pin_field(field, value):
    ib = Session()
    setattr(ib.contract, field, value)
    with pytest.raises(PilotLimitError, match="CONTRACT"):
        _read(ib)
    ib.client.reqTickByTickData.assert_not_called()


@pytest.mark.parametrize("count", [0, 2])
def test_single_qualified_contract_required(count):
    ib = Session()
    ib.qualifyContracts.return_value = [ib.contract] * count
    with pytest.raises(PilotLimitError, match="CONTRACT"):
        _read(ib)
    ib.client.reqTickByTickData.assert_not_called()


def test_unknown_symbol_never_qualifies():
    ib = Session()
    with _reader(ib) as read, pytest.raises(PilotLimitError, match="CONTRACT"):
        read("QQQ")
    assert [c.args[0].symbol for c in ib.qualifyContracts.call_args_list] == ["QLD"]


@pytest.mark.parametrize("events", [
    [], TYPES, [*TYPES, TRADE], [BID, TRADE],
    [TYPES[0], BID, TRADE], [TYPES[1], BID, TRADE],
    [("marketDataType", 999, 1), BID, TRADE],
    [BID, *EVENTS], [*TYPES, TRADE, (BID[0], LAST, *BID[2:])],
    [*TYPES, BID, (TRADE[0], BOOK, *TRADE[2:])],
    [*TYPES, (BID[0], BOOK, T), *EVENTS],
])
def test_no_mixing_missing_unconfirmed_or_wrong_streams(events):
    ib = Session()
    ib.events = list(events)
    with pytest.raises(PilotLimitError, match="UNAVAILABLE"):
        _read(ib)
    ib.check_cleanup()


@pytest.mark.parametrize("stream", [BOOK, LAST])
@pytest.mark.parametrize("kind", [None, True, 1.0, 2, 3, 4])
def test_non_live_type_latches_even_after_complete_ticks(stream, kind):
    ib = Session()
    ib.events.extend([("marketDataType", stream, kind), ("marketDataType", stream, 1)])
    with pytest.raises(PilotLimitError, match="UNAVAILABLE"):
        _read(ib)
    ib.check_cleanup()


@pytest.mark.parametrize("event, position, value", [
    (BID, 2, None), (BID, 2, 0), (BID, 2, True), (BID, 2, T * 1000),
    (BID, 3, 0), (BID, 3, float("nan")), (BID, 3, 51), (BID, 4, None),
    (BID, 4, float("inf")),
])
def test_bad_tick_cannot_be_repaired_by_later_event(event, position, value):
    ib = Session()
    bad = (*event[:position], value, *event[position + 1:])
    ib.events = [*TYPES, bad, BID, TRADE]
    with pytest.raises(PilotLimitError):
        _read(ib)
    ib.check_cleanup()


def test_unrelated_callbacks_forwarded_and_old_requests_cannot_supply_next_quote(monkeypatch):
    ib = Session()
    other = ib.wrapper.startTicker(999, Stock("XYZ"), "Last")
    ib.events.insert(0, ("marketDataType", 999, 3))
    clock = Mock()
    clock.monotonic.return_value = 0
    monkeypatch.setattr(v2_pilot_quotes, "time", clock)
    with _reader(ib) as reader:
        assert reader("QLD").market_data_type == 1 and other.marketDataType == 3
    with pytest.raises(PilotLimitError):
        reader("QLD")
    clock.monotonic.return_value = 15
    ib.client.getReqId.side_effect = [81, 82]
    ib.events = list(EVENTS)
    with pytest.raises(PilotLimitError, match="UNAVAILABLE"):
        _read(ib)


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan"), True])
def test_unbounded_wait_rejected(timeout):
    ib = Session()
    ib.RequestTimeout = timeout
    with pytest.raises(ValueError):
        _read(ib)
    ib.qualifyContracts.assert_not_called()


def test_late_update_does_not_extend_the_shared_deadline(monkeypatch):
    ib = Session()
    clock = Mock()
    clock.monotonic.side_effect = [0.0, 0.0, 1.0, 2.1]
    monkeypatch.setattr(v2_pilot_quotes, "time", clock)
    with pytest.raises(PilotLimitError, match="UNAVAILABLE"):
        _read(ib)
    ib.check_cleanup()


@pytest.mark.parametrize("ids", [[1, 1], [-1, 2], [None, 3], [True, 2]])
def test_request_ids_must_be_distinct_and_valid(ids):
    ib = Session()
    ib.client.getReqId.side_effect = ids
    with pytest.raises(PilotLimitError):
        _read(ib)
    ib.client.reqTickByTickData.assert_not_called()


@pytest.mark.parametrize("hook", HOOKS)
def test_missing_hook_fails_before_subscription(hook):
    ib = Session()
    setattr(ib.wrapper, hook, None)
    with pytest.raises(PilotLimitError):
        _read(ib)
    ib.client.reqTickByTickData.assert_not_called()


@pytest.mark.parametrize("fault", ["subscribe", "wait", "cancel", "mutated"])
def test_failure_always_restores_hooks_and_cancels_both_requests(fault):
    ib = Session()
    if fault == "subscribe":
        ib.client.reqMktData.side_effect = RuntimeError()
    elif fault == "wait":
        ib.waitOnUpdate = Mock(side_effect=RuntimeError())
    elif fault == "cancel":
        ib.client.cancelMktData.side_effect = RuntimeError()
    else:
        ib.client.reqTickByTickData.side_effect = lambda *_: setattr(ib.contract, "conId", 2)
    with pytest.raises((RuntimeError, PilotLimitError)):
        _read(ib)
    ib.check_cleanup()


@pytest.mark.parametrize("stale", ["book", "trade", "neither"])
def test_market_gate_uses_only_raw_book_time(stale):
    ib = Session()
    if stale == "trade":
        ib.events[-1] = (*TRADE[:3], f"50;1;{(T - 20) * 1000};100;50;true")
    if stale == "book":
        ib.events[-2] = (*BID[:2], T - 20, *BID[3:])
    with _reader(ib) as read:
        result = read_pilot_market(
            ib, limits=replace(LIMITS, calendar_version=version("pandas_market_calendars")),
            read_quote=read, utc_now=lambda: NOW, monotonic=lambda: 0,
        )
    if stale != "book":
        assert result.quotes["QLD"].as_of == NOW - timedelta(seconds=2)
    else:
        assert not result.quotes and result.reason == "PILOT_QUOTE_TIME"


@pytest.mark.parametrize("fail_first", [True, False])
def test_pacing_is_per_contract_across_sessions_even_after_failed_open(monkeypatch, fail_first):
    clock = Mock()
    clock.monotonic.return_value = 100.0
    monkeypatch.setattr(v2_pilot_quotes, "time", clock)
    first = Session()
    if fail_first:
        first.events.clear()
        with pytest.raises(PilotLimitError, match="UNAVAILABLE"):
            _read(first)
    else:
        _read(first)
    first.check_cleanup()
    clock.monotonic.return_value = 114.999
    early = Session()
    with pytest.raises(PilotLimitError, match="PACING"):
        _read(early)
    early.client.reqTickByTickData.assert_not_called()
    early.client.reqMktData.assert_not_called()
    assert early.original == tuple(getattr(early.wrapper, name) for name in HOOKS)
    clock.monotonic.return_value = 115.0
    assert _read(Session()).symbol == "QLD"


def test_reads_are_pure_and_latch_downgrade_after_open():
    ib = Session()
    with _reader(ib) as read:
        ib.waitOnUpdate = Mock(side_effect=AssertionError("read waited on SDK"))
        first = read("QLD")
        assert read("QLD") == first
        ib.wrapper.tickByTickBidAsk(BOOK, T - 1, 50, 50.01, 1, 1, TickAttribBidAsk())
        ib.wrapper.tickString(LAST, 77, f"50.01;1;{T * 1000};100;50;true")
        latest = read("QLD")
        assert latest.event_time == NOW - timedelta(seconds=1) and latest.trade_time == NOW
        assert latest.ask == latest.trade_price == Decimal("50.01")
        ib.wrapper.marketDataType(LAST, 3)
        ib.wrapper.marketDataType(LAST, 1)
        with pytest.raises(PilotLimitError, match="UNAVAILABLE"):
            read("QLD")
        ib.client.cancelTickByTickData.assert_not_called()
        ib.client.cancelMktData.assert_not_called()
    ib.check_cleanup()


@pytest.mark.parametrize("req_id, code", [
    *[(-1, code) for code in (1100, 1101, 1300, 2103, 2105, 2157, 10197, 354, 10167)],
    (BOOK, 200), (LAST, 200),
])
def test_stream_error_invalidates_until_next_cycle(monkeypatch, req_id, code):
    ib = Session()
    clock = Mock()
    clock.monotonic.return_value = 0
    monkeypatch.setattr(v2_pilot_quotes, "time", clock)
    with _reader(ib) as read:
        ib.wrapper.error(req_id, code, "lost", "")
        ib.wrapper.error(-1, 1102, "maintained", "")
        ib.events = list(EVENTS)
        ib.waitOnUpdate(timeout=1)
        with pytest.raises(PilotLimitError, match="UNAVAILABLE"):
            read("QLD")
    ib.check_cleanup()
    clock.monotonic.return_value = 15
    ib.client.getReqId.side_effect = [81, 82]
    ib.events = [(method, req + 10, *fields) for method, req, *fields in EVENTS]
    with _reader(ib) as read:
        ib.wrapper.error(req_id, 200, "unrelated", "")
        assert read("QLD").ask == 50


def _attach_streams(live):
    session = Session()
    ib = live.runtime.ib
    ib.wrapper, ib.client, ib.errorEvent = session.wrapper, session.client, session.errorEvent
    ib.RequestTimeout = session.RequestTimeout
    ib.client.clientId = 1
    ib.client.getReqId.side_effect = range(71, 171)
    ib.reqMarketDataType = session.reqMarketDataType
    ib.waitOnUpdate = Mock(side_effect=session.waitOnUpdate)
    return session


def _run_with_final_bid_ask(monkeypatch, paper, book, bid, ask):
    from interactive_brokers_platform.application.v2_pilot_runtime import PilotRuntime
    from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
    from tests.test_v2_pilot_facts import DAY
    from tests.test_v2_pilot_per_call import _three_symbols

    open_quotes = PilotRuntime.open_quotes
    pilot = _three_symbols(monkeypatch, paper=paper)
    monkeypatch.setattr(PilotRuntime, "open_quotes", open_quotes)
    session = _attach_streams(pilot)
    # GLDM is subscribed first, followed by QLD and QNDX.
    for offset in (2, 4):
        session.events.extend((method, req + offset, *fields) for method, req, *fields in EVENTS)
    repeat_quotes(monkeypatch, pilot, session)
    ib = pilot.ib
    reads = 0

    def positions():
        nonlocal reads
        reads += 1
        if reads == 5:
            session.sdk.client.decoder.interpret(["99", str(book + 6), "3", str(T - 1), bid, ask, "1", "1", "0"])
        return ib.positions

    ib.reqPositions = positions
    receipt = run_pilot_rehearsal(runtime=pilot.runtime, signal_date=DAY) if paper else pilot.run()
    assert reads >= 6, receipt.reasons
    return pilot, receipt


@pytest.mark.parametrize("paper", [True, False], ids=["paper", "live"])
@pytest.mark.parametrize("book,bid,ask,reason", [
    (BOOK, "49.80", "50.00", "PILOT_QUOTE_SPREAD"),
    (BOOK, "49.49", "49.50", "PILOT_LIMIT_DEVIATION"),
    (BOOK, "49.98", "50.00", None),
    (BOOK + 4, "50.00", "50.01", None),
    (BOOK + 4, "49.94", "50.00", "PILOT_LIMIT_DEVIATION"),
])
def test_bid_ask_during_final_positions(monkeypatch, paper, book, bid, ask, reason):
    from tests.pilot_live_support import LIMITS as approved

    if book != BOOK:
        monkeypatch.setitem(approved, "max_limit_deviation_bps", 5)
    pilot, receipt = _run_with_final_bid_ask(monkeypatch, paper, book, bid, ask)
    assert receipt.evidence and receipt.evidence.decision and receipt.evidence.decision.final
    decision = receipt.evidence.decision
    if reason:
        assert (receipt.status, receipt.reasons) == ("blocked", (reason,))
        assert (decision.final_check_reasons, decision.final_check_completed) == ((reason,), False)
        assert (pilot.ib.writes, receipt.evidence.place_calls, receipt.evidence.rejected) == ([], 0, 1)
        assert not pilot.risk.read_state().pending
    else:
        assert receipt.status == "completed" and decision.final_check_completed
        [(contract, order)] = pilot.ib.writes
        assert (contract.symbol, order.totalQuantity, order.lmtPrice) == ("GLDM", 1, 50)


def _streaming_cycle(monkeypatch):
    import json

    from tests.pilot_live_support import Harness

    live = Harness(monkeypatch, streaming=True)
    name = "pilot-execution-limits.v1"
    limits = json.loads(live.docs[name])
    limits["allowed_symbols"].append("SHY")
    limits["execution_universe"]["SHY"] = dict(signal_symbol="SHY", con_id=987, primary_exchange="OTHER")
    for key in ("max_position_usd_by_symbol", "nominal_caps", "product_leverage_factors"):
        limits[key]["SHY"] = limits[key]["QLD"]
    live.docs[name] = json.dumps(limits)
    with monkeypatch.context() as setup:
        from interactive_brokers_platform.application.v2_pilot_runtime import PilotRuntime

        setup.setattr(PilotRuntime, "open_quotes", lambda r, limits: nullcontext(
            lambda symbol: replace(live.quote, symbol=symbol)))
        live.initialize()
    session = _attach_streams(live)
    for method, req, *fields in EVENTS:
        session.events.append((method, req + 2, *fields))
    repeat_quotes(monkeypatch, live, session)
    return live, session


@pytest.mark.parametrize("timing", ["qualification", "positions"])
@pytest.mark.parametrize("codes", [(1100, 1101), (1102,)])
def test_stream_loss_before_placement(monkeypatch, timing, codes):
    from interactive_brokers_platform.application.v2_pilot_plan import V2Weights, build_pilot_planner

    live, session = _streaming_cycle(monkeypatch)
    weights = V2Weights({"QLD": 0.12}, {"QLD": 0.1}, True, ())
    live.runtime = replace(live.runtime, plan=build_pilot_planner(lambda *_: weights))
    ib = live.ib
    ib.RequestTimeout = session.RequestTimeout = 10
    delivered = []

    def interrupt():
        if ib.qualified == 5 and not delivered:
            for code in codes:
                if code != 1100:
                    ib.now += timedelta(seconds=2)
                session.wrapper.error(-1, code, "connectivity", "")
                delivered.append(code)

    def positions():
        interrupt()
        return ib.positions

    if timing == "qualification":
        ib.on_qualify = interrupt
    else:
        ib.reqPositions = positions
    receipt = live.run()
    assert tuple(delivered) == codes
    if codes == (1102,):
        assert receipt.status == "completed" and len(ib.writes) == 1, receipt.reasons
    else:
        assert receipt.status == "blocked" and receipt.reasons == ("PILOT_QUOTE_UNAVAILABLE",)
        assert not ib.writes and not live.risk.read_state().pending
    assert ib.client.reqTickByTickData.call_count == ib.client.reqMktData.call_count == 4
    assert len(session.errorEvent) == session.original_listeners


def _mark_position(live, session, ask, seconds):
    from tests.test_v2_pilot_live_working_settlement import _tick

    _tick(live, seconds)
    now = int(live.ib.now.timestamp())
    nav = 790 + 4 * ask
    live.ib.values["NetLiquidation"].value = str(nav)
    live.ib.values["UnrealizedPnL"].value = str(nav - 1000)
    book = BOOK + live.ib.client.getReqId.call_count
    session.events = [
        ("marketDataType", book, 1), ("marketDataType", book + 1, 1),
        ("tickByTickBidAsk", book, now, ask - 0.01, ask, 1, 1, None),
        ("tickString", book + 1, 77, f"{ask};1;{now * 1000};100;{ask};true"),
    ]


@pytest.mark.parametrize("recovery_seconds", [59, 60])
def test_daily_loss_persists_when_scaling_reader_construction_times_out(monkeypatch, recovery_seconds):
    from interactive_brokers_platform.application.v2_pilot_plan import (
        V2Weights, build_pilot_planner, build_scaling_reader,
    )
    from tests.pilot_live_support import Harness
    from tests.test_v2_pilot_plan import SCALING, _row

    live = Harness(monkeypatch, streaming=True)
    session = _attach_streams(live)
    ib = live.ib
    monkeypatch.setattr(v2_pilot_quotes, "time", Mock(monotonic=live.runtime.monotonic))
    ib.values["TotalCashValue"].value = ib.values["SettledCash"].value = "790"
    ib.positions = [Position(live.ns.account_id, session.contract, 4, 52.50)]
    monkeypatch.setattr(live, "seed_baseline", partial(live.seed_baseline, cash_usd=Decimal(790), positions={"QLD": 4}))
    _mark_position(live, session, 52.50, 0)
    live.initialize()
    read_state = Mock(return_value=_row(SCALING))
    weights = V2Weights({"QLD": 0.245}, {"QLD": 0.245}, True, ())
    live.runtime = replace(live.runtime, plan=build_pilot_planner(lambda *_: weights),
                           build_scaling_reader=lambda: build_scaling_reader(read_state))
    for minute in range(1, 18):
        _mark_position(live, session, 52.50 - 0.25 * minute, 60)
        receipt = live.run()
        assert receipt.status == "completed", receipt.reasons
    assert not ib.writes and not live.risk.read_state().daily_latched_at
    _mark_position(live, session, 47.50, 60)
    read_state.side_effect = TimeoutError
    before = ib.refreshes
    with pytest.raises(TimeoutError):
        live.run()
    assert ib.refreshes == before + 1
    assert live.risk.read_state().daily_latched_at == ib.now
    read_state.side_effect = None
    _mark_position(live, session, 48, recovery_seconds)
    live.runtime = replace(live.runtime, sleep=lambda delay: _mark_position(live, session, 48, delay))
    receipt = live.run()
    assert receipt.status == "blocked" and "PILOT_DAILY_LOSS_LATCHED" in receipt.reasons
    assert read_state.call_count == 19 and not ib.writes


@pytest.mark.parametrize("stale_final", [False, True])
def test_streams_reopened_after_commission_wait_and_before_reservation(monkeypatch, stale_final):
    from interactive_brokers_platform.application import v2_pilot_live_factory as factory

    live, session = _streaming_cycle(monkeypatch)
    ib = live.runtime.ib
    snapshots = []
    collect = factory.collect_pilot_facts

    def observe(**kwargs):
        snapshot = collect(**kwargs)
        snapshots.append(snapshot)
        cancelled = min(len(snapshots) - 1, 3) * 2
        assert ib.client.cancelMktData.call_count == ib.client.cancelTickByTickData.call_count == cancelled
        if len(snapshots) < 3:
            return replace(snapshot, unreported=("synthetic",))
        return snapshot

    def qualify():
        if stale_final and ib.qualified == 9:
            ib.wrapper.tickByTickBidAsk(BOOK + 12, T - 20, 49.99, 50, 1, 1, None)

    ib.on_qualify = qualify
    monkeypatch.setattr(factory, "collect_pilot_facts", observe)
    result = live.run()
    if stale_final:
        assert result.reasons == ("PILOT_QUOTE_TIME",) and not ib.writes
        assert len(snapshots) == 4
    else:
        assert result.status == "completed", result.reasons
        assert len(snapshots) == 5 and len(ib.writes) == 1
        assert ib.writes[0][0].conId == 123
    assert ib.waitOnUpdate.call_count == 4 and ib.qualified == 9
    assert [(c.args[1].conId, c.args[2]) for c in ib.client.reqTickByTickData.call_args_list] == [
        (123, "BidAsk"), (987, "BidAsk"),
    ] * 4
    assert [(c.args[1].conId, c.args[2]) for c in ib.client.reqMktData.call_args_list] == [
        (123, "375"), (987, "375"),
    ] * 4
    assert ib.client.cancelTickByTickData.call_args_list == [call(k + n) for n in range(0, 16, 4) for k in (73, 71)]
    assert ib.client.cancelMktData.call_args_list == [call(k + n) for n in range(0, 16, 4) for k in (74, 72)]
    assert session.original == tuple(getattr(ib.wrapper, name) for name in HOOKS)

def test_quote_cleanup_disconnect_cannot_mask_unknown_submission(monkeypatch):
    from tests.pilot_outcome_support import _unknown_submission

    live, session = _streaming_cycle(monkeypatch)
    session.client.cancelMktData.side_effect = [None, None, ConnectionError(), ConnectionError()]
    _unknown_submission(live, "disconnect")
    assert session.client.cancelMktData.call_count == session.client.cancelTickByTickData.call_count == 4
    assert session.original == tuple(getattr(session.wrapper, name) for name in HOOKS)
