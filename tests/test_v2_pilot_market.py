"""Offline IB events, broker clock and the actual QPK NYSE calendar."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from importlib.metadata import version
from unittest.mock import Mock

import pytest
from quant_platform_kit.risk.pilot_execution_limits import PilotExecutionLimits, PilotQuote

from interactive_brokers_platform.application import v2_pilot_market as market


NOW = datetime(2025, 7, 2, 15, tzinfo=timezone.utc)
SECOND = timedelta(seconds=1)


@pytest.fixture
def limits():
    return Mock(
        spec=PilotExecutionLimits,
        allowed_symbols=frozenset({"QQQ", "SHY"}),
        allowed_quote_sources=frozenset({"live-feed"}),
        max_quote_age_seconds=Decimal(10),
        max_half_spread_bps=Decimal(10),
        max_clock_skew_seconds=Decimal(2),
        max_clock_rtt_ms=Decimal(1000),
        calendar_version=version("pandas_market_calendars"),
    )


def event(symbol, now=NOW):
    return market.BrokerQuote(
        symbol=symbol, currency="USD", security_type="STK",
        source="live-feed", market_data_type=1,
        bid=99.9, ask=100.1, event_time=now,
        trade_price=100, trade_time=now,
    )


def cycle(limits, *, now=NOW, ib=None, reader=None, utc_now=None, elapsed=0.0, read_seconds=0.0):
    if ib is None:
        ib = Mock()
        ib.reqCurrentTime.return_value = now
    return market.read_pilot_market(
        ib,
        limits=limits,
        read_quote=reader or (lambda symbol: event(symbol, now)),
        utc_now=utc_now or (lambda: now),
        monotonic=Mock(side_effect=[0.0, elapsed, elapsed + read_seconds]),
    )


def test_complete_batch_at_inclusive_limits_and_one_clock_read(limits):
    ib = Mock()
    ib.reqCurrentTime.return_value = NOW
    # The server's whole second can extend to NOW + 1s.
    stamp = NOW - 9 * SECOND
    reader = Mock(side_effect=lambda symbol: event(symbol, stamp))
    result = cycle(limits, ib=ib, reader=reader)
    ib.reqCurrentTime.assert_called_once_with()
    assert reader.call_count == 2
    assert result.allowed and result.clock_offset == timedelta(0)
    assert result.quotes == {
        symbol: PilotQuote(symbol, Decimal("99.9"), Decimal("100.1"), "USD", "live-feed", stamp)
        for symbol in limits.allowed_symbols
    }


@pytest.mark.parametrize(("change", "reason"), [
    ({"source": "unknown"}, "SOURCE"),
    ({"market_data_type": 2}, "NOT_LIVE"),
    ({"market_data_type": 3}, "NOT_LIVE"),
    ({"market_data_type": 4}, "NOT_LIVE"),
    ({"market_data_type": None}, "NOT_LIVE"),
    ({"symbol": "QQQ"}, "CONTRACT"),
    ({"currency": "HKD"}, "CONTRACT"),
    ({"security_type": "OPT"}, "CONTRACT"),
    ({"event_time": NOW - timedelta(seconds=10, microseconds=1)}, "TIME"),
    ({"event_time": NOW + SECOND}, "TIME"),
    ({"event_time": NOW.replace(tzinfo=None)}, "INVALID"),
    ({"event_time": None}, "INVALID"),
    ({"bid": 0}, "PRICE"),
    ({"bid": 101}, "PRICE"),
    ({"ask": None}, "INVALID"),
    ({"ask": float("nan")}, "INVALID"),
    ({"bid": float("inf")}, "INVALID"),
    ({"ask": Decimal("100.10001")}, "SPREAD"),
])
def test_one_bad_event_withholds_all_quotes(limits, change, reason):
    def reader(symbol):
        row = event(symbol)
        return replace(row, **change) if symbol == "SHY" else row

    result = cycle(limits, reader=reader)
    assert not result.allowed and not result.quotes
    assert result.reason == f"PILOT_QUOTE_{reason}"


@pytest.mark.parametrize("price", [None, 0, Decimal("99.99"), Decimal("1000000")])
def test_exact_midpoint_boundary_ignores_trade(limits, price):
    def reader(symbol):
        return replace(event(symbol), trade_price=price, trade_time=None)

    assert cycle(limits, reader=reader).allowed
    wider = Decimal("100.100000000000000000000000000001")
    assert cycle(limits, reader=lambda s: replace(reader(s), ask=wider)).reason == "PILOT_QUOTE_SPREAD"


def test_approved_limits_can_be_tighter(limits):
    limits.max_half_spread_bps = Decimal(9)
    assert cycle(limits).reason == "PILOT_QUOTE_SPREAD"
    limits.max_quote_age_seconds = Decimal(1)
    result = cycle(limits, reader=lambda symbol: event(symbol, NOW - 2 * SECOND))
    assert result.reason == "PILOT_QUOTE_TIME"


@pytest.mark.parametrize(("key", "value"), [
    ("allowed_symbols", frozenset()),
    ("allowed_quote_sources", frozenset()),
    ("max_half_spread_bps", Decimal(25)),
    ("max_quote_age_seconds", Decimal(11)),
    ("max_clock_skew_seconds", Decimal(3)),
])
def test_missing_or_overly_permissive_approval(limits, key, value):
    setattr(limits, key, value)
    assert cycle(limits).reason == "PILOT_APPROVAL_INVALID"


def test_reader_failure_never_reuses_a_previous_cycle(limits):
    assert cycle(limits).allowed
    result = cycle(limits, reader=Mock(side_effect=TimeoutError("unavailable")))
    assert result.reason == "PILOT_QUOTE_UNAVAILABLE" and not result.quotes


@pytest.mark.parametrize(("start_ms", "allowed"), [
    (-1001, False),  # upper offset +2.001s
    (-1000, True),   # [0, +2s]
    (1000, True),    # [-2s, 0]
    (1001, False),  # lower offset -2.001s
])
def test_both_clock_offset_bounds_must_fit(limits, start_ms, allowed):
    ib = Mock()
    ib.reqCurrentTime.return_value = NOW
    before = NOW + timedelta(milliseconds=start_ms)
    result = cycle(
        limits, ib=ib, elapsed=1.0,
        utc_now=Mock(side_effect=[before, before + SECOND, before + SECOND]),
    )
    assert result.clock_offset == NOW - (before + SECOND / 2)
    assert result.allowed is allowed
    if not allowed:
        assert result.reason == "PILOT_CLOCK_SKEW" and not result.quotes


def test_asymmetric_round_trip_hides_excessive_skew(limits):
    before = NOW - timedelta(milliseconds=300)
    after = before + timedelta(milliseconds=800)
    ib = Mock()
    # Sampled 50ms after the request with the broker 2.25s ahead.
    ib.reqCurrentTime.return_value = NOW + 2 * SECOND
    result = cycle(limits, ib=ib, elapsed=0.8, utc_now=Mock(side_effect=[before, after, after]))
    assert result.clock_offset == timedelta(seconds=1.9)
    assert result.reason == "PILOT_CLOCK_SKEW" and not result.quotes


@pytest.mark.parametrize("field", ["event_time", "trade_time"])
def test_integer_server_time_hides_stale_event(limits, field):
    before = NOW + timedelta(milliseconds=900)
    after = NOW + timedelta(milliseconds=920)
    stamp = after - timedelta(seconds=10.6)
    result = cycle(
        limits, elapsed=0.02, utc_now=Mock(side_effect=[before, after, after]),
        reader=lambda symbol: replace(event(symbol), **{field: stamp}),
    )
    assert result.clock_offset == timedelta(seconds=-0.91)
    if field == "event_time":
        assert result.reason == "PILOT_QUOTE_TIME" and not result.quotes
    else:
        assert result.allowed


@pytest.mark.parametrize("elapsed", [-0.1, 1.001, float("nan")])
def test_bad_round_trip(limits, elapsed):
    assert cycle(limits, elapsed=elapsed).reason == "PILOT_CLOCK_INVALID"


@pytest.mark.parametrize("server", [None, NOW.replace(tzinfo=None), TimeoutError()])
def test_server_clock_missing_or_failed(limits, server):
    ib = Mock()
    ib.reqCurrentTime.side_effect = [server]
    assert cycle(limits, ib=ib).reason == "PILOT_CLOCK_INVALID"


def test_clock_moving_backwards(limits):
    clock = Mock(side_effect=[NOW, NOW, NOW - SECOND])
    assert cycle(limits, utc_now=clock).reason == "PILOT_CLOCK_INVALID"


@pytest.mark.parametrize(("instant", "allowed"), [
    ("2025-01-02T14:29:59Z", False),
    ("2025-01-02T14:30:00Z", True),
    ("2025-01-02T21:00:00Z", False),
    ("2025-07-02T13:30:00Z", True),
    ("2025-07-02T20:00:00Z", False),
    ("2025-07-03T16:59:58Z", True),
    ("2025-07-03T16:59:59Z", False),
    ("2025-07-03T17:00:00Z", False),
    ("2025-07-03T18:00:00Z", False),
    ("2025-07-04T15:00:00Z", False),
])
def test_regular_session_dst_early_close_and_holiday(limits, instant, allowed):
    result = cycle(limits, now=datetime.fromisoformat(instant))
    assert result.allowed is allowed
    if not allowed:
        assert result.reason == "FUSE_SESSION_BLOCKED" and not result.quotes


@pytest.mark.parametrize("cutoff", ["2025-07-02T19:30:00Z", "2025-07-03T16:30:00Z"])
def test_placement_cutoff_uses_regular_and_early_xnys_closes(limits, cutoff):
    boundary = datetime.fromisoformat(cutoff)
    market = cycle(limits, now=boundary)
    assert market.allowed and market.market_close == boundary + timedelta(minutes=30)
    assert not market.placement_closed(boundary - SECOND)
    assert market.placement_closed(boundary)
    assert market.placement_closed(boundary + SECOND)


def test_collection_crosses_early_close(limits):
    close = datetime.fromisoformat("2025-07-03T17:00:00Z")
    start = close - 2 * SECOND
    clock = Mock(side_effect=[start, start, close])
    result = cycle(limits, now=start, utc_now=clock, read_seconds=2.0)
    assert result.reason == "FUSE_SESSION_BLOCKED"


def test_clock_rollback_during_reads_masks_early_close(limits):
    start = datetime.fromisoformat("2025-07-03T16:59:55Z")
    clock = Mock(side_effect=[start, start, start + SECOND])
    result = cycle(limits, now=start, utc_now=clock, read_seconds=12.0)
    assert result.reason == "PILOT_CLOCK_INVALID" and not result.quotes


def test_read_duration_uses_later_bound_even_within_clock_tolerance(limits):
    clock = Mock(side_effect=[NOW, NOW, NOW + SECOND])
    result = cycle(
        limits, utc_now=clock, read_seconds=1.01,
        reader=lambda symbol: event(symbol, NOW - 8 * SECOND),
    )
    assert result.reason == "PILOT_QUOTE_TIME" and not result.quotes


def test_clock_jumps_forward_during_reads(limits):
    clock = Mock(side_effect=[NOW, NOW, NOW + SECOND])
    result = cycle(limits, utc_now=clock, read_seconds=0.1)
    assert result.reason == "PILOT_CLOCK_INVALID" and not result.quotes


def test_calendar_unavailable_or_unapproved(limits, monkeypatch):
    monkeypatch.setattr(market, "resolve_market_session", lambda **kw: (None, ValueError()))
    assert cycle(limits).reason == "PILOT_CALENDAR_INVALID"
    limits.calendar_version = "different"
    monkeypatch.setattr(market, "resolve_market_session", lambda **kw: (None, None))
    assert cycle(limits).reason == "PILOT_CALENDAR_INVALID"


def test_slow_read_expires_first_quote(limits):
    later = NOW + 11 * SECOND
    result = cycle(
        limits, utc_now=Mock(side_effect=[NOW, NOW, later]), read_seconds=11.0,
        reader=lambda symbol: event(symbol, NOW if symbol == "QQQ" else later),
    )
    assert result.reason == "PILOT_QUOTE_TIME" and not result.quotes
