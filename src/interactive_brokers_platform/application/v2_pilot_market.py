"""Read-only market admission for one US equity pilot cycle."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Context, Decimal, Inexact, localcontext
from functools import partial
from importlib.metadata import version
import time
from types import MappingProxyType
from typing import Any

from quant_platform_kit.markets.sessions import MarketSessionWindow, resolve_market_session
from quant_platform_kit.risk.pilot_execution_limits import PilotExecutionLimits, PilotLimitError, PilotQuote
from quant_platform_kit.risk.pilot_live_cap import exact_decimal

from .v2_pilot_config import DELAYED, delayed_limits
from .v2_pilot_rehearsal import PilotChecks
from .v2_pilot_trade_evidence import check

WINDOW_POLICY = "xnys-close-minus-30m-v1"
PLACEMENT_CLOSED = "PILOT_PLACEMENT_WINDOW_CLOSED"
_MAX_TRADE_AGE_SECONDS = 2700


@dataclass(frozen=True)
class BrokerQuote:
    """One confirmed subscription. Delayed books use adjusted local receipt time."""

    symbol: str
    currency: str
    security_type: str
    source: str
    market_data_type: int
    bid: Decimal | float
    ask: Decimal | float | None
    event_time: datetime
    trade_price: Decimal | float | None = None
    trade_time: datetime | None = None


@dataclass(frozen=True)
class PilotMarketDecision:
    reason: str | None
    quotes: Mapping[str, PilotQuote] = field(default_factory=dict)
    clock_offset: timedelta | None = None
    recheck: Callable[[datetime], str | None] | None = field(default=None, compare=False, repr=False)
    market_open: datetime | None = None
    market_close: datetime | None = None
    recheck_quotes: Callable[[datetime, Callable[[str], BrokerQuote]], Mapping[str, PilotQuote]] | None = field(
        default=None, compare=False, repr=False,
    )
    sample_check: Callable[[datetime], str | None] | None = field(default=None, compare=False, repr=False)

    def placement_closed(self, now: datetime) -> bool:
        assert self.market_close is not None
        return now >= self.market_close - timedelta(minutes=30)

    @property
    def allowed(self) -> bool:
        return self.reason is None


def _utc(instant: datetime) -> datetime:
    if instant.utcoffset() is None:
        raise ValueError("missing timezone")
    return instant.astimezone(timezone.utc)


def _seconds(duration: timedelta) -> Decimal:
    return Decimal(duration // timedelta(microseconds=1)) / 1_000_000


def _check_elapsed(wall: timedelta, elapsed: Decimal) -> None:
    # Allow 50 ms for scheduling between the two clock reads.
    if wall < timedelta(0) or elapsed < 0 or abs(_seconds(wall) - elapsed) > Decimal("0.05"):
        raise ValueError("inconsistent clocks")


@dataclass(frozen=True)
class _ClockSample:
    local: datetime
    tick: float
    earliest: datetime
    latest: datetime
    offset: timedelta  # Request midpoint estimate for diagnostics only.
    checks: PilotChecks | None = None

    def exceeds_skew(self, limits: PilotExecutionLimits) -> bool:
        worst = max(abs(self.earliest - self.local), abs(self.latest - self.local))
        seconds = _seconds(worst)
        exceeds = seconds > limits.max_clock_skew_seconds
        if self.checks is not None:
            self.checks.clock_offset_seconds = check(seconds, limits.max_clock_skew_seconds, not exceeds)
        return exceeds

    def in_session(self, window: MarketSessionWindow) -> bool:
        return all(window.is_open_at(t) for t in (self.local, self.earliest, self.latest))

    def advance(self, local: datetime, tick: float) -> _ClockSample:
        wall = local - self.local
        elapsed = exact_decimal(tick - self.tick, "elapsed")
        _check_elapsed(wall, elapsed)
        # Even within tolerance, keep the full range of plausible times.
        duration = timedelta(seconds=float(elapsed))
        return _ClockSample(
            local, tick, self.earliest + min(wall, duration),
            self.latest + max(wall, duration), self.offset, self.checks,
        )


def _measure_clock(
    ib: Any,
    limits: PilotExecutionLimits,
    utc_now: Callable[[], datetime],
    monotonic: Callable[[], float],
    checks: PilotChecks | None,
) -> _ClockSample:
    before = _utc(utc_now())
    start = monotonic()
    server = _utc(ib.reqCurrentTime())
    end = monotonic()
    after = _utc(utc_now())
    elapsed = exact_decimal(end - start, "elapsed")
    wall = after - before
    _check_elapsed(wall, elapsed)
    if max(elapsed, _seconds(wall)) * 1000 > limits.max_clock_rtt_ms:
        raise ValueError("invalid round trip")
    # IB reports a whole second sampled anywhere between request and reply.
    # At receipt the broker may already be a full round trip past that second.
    latest = server + timedelta(seconds=1) + max(wall, timedelta(seconds=end - start))
    return _ClockSample(after, end, server, latest, server - (before + wall / 2), checks)


def _quote_time(
    symbol: str, event: BrokerQuote, limits: PilotExecutionLimits, window: MarketSessionWindow, clock: _ClockSample,
) -> datetime:
    as_of = _utc(event.event_time)
    age = _seconds(clock.latest - as_of)
    invalid = not window.is_open_at(as_of) or as_of > clock.earliest or age > limits.max_quote_age_seconds
    if clock.checks is not None:
        clock.checks.quote_age_seconds[f"{symbol}.quote"] = check(age, limits.max_quote_age_seconds, not invalid)
    if invalid:
        raise PilotLimitError("PILOT_QUOTE_TIME")
    if event.source == DELAYED:
        if event.trade_time is None:
            raise PilotLimitError("PILOT_QUOTE_TIME")
        trade = _utc(event.trade_time)
        age = _seconds(clock.latest - trade)
        valid = window.is_open_at(trade) and trade <= clock.earliest and age <= _MAX_TRADE_AGE_SECONDS
        if clock.checks is not None:
            clock.checks.quote_age_seconds[f"{symbol}.trade"] = check(age, _MAX_TRADE_AGE_SECONDS, valid)
        if not valid:
            raise PilotLimitError("PILOT_QUOTE_TIME")
    return as_of


def _quote(
    symbol: str,
    event: BrokerQuote,
    limits: PilotExecutionLimits,
    window: MarketSessionWindow,
    clock: _ClockSample,
) -> PilotQuote:
    if event.symbol != symbol or event.currency != "USD" or event.security_type != "STK":
        raise PilotLimitError("PILOT_QUOTE_CONTRACT")
    expected = 3 if limits.allowed_quote_sources == {DELAYED} else 1
    if type(event.market_data_type) is not int or event.market_data_type != expected:
        raise PilotLimitError("PILOT_QUOTE_NOT_LIVE")
    if not event.source or event.source not in limits.allowed_quote_sources:
        raise PilotLimitError("PILOT_QUOTE_SOURCE")

    as_of = _quote_time(symbol, event, limits, window, clock)
    bid = exact_decimal(event.bid, "bid")
    ask = exact_decimal(event.ask, "ask")
    if not 0 < bid <= ask:
        raise PilotLimitError("PILOT_QUOTE_PRICE")
    # Cross-multiply the half-spread against the midpoint without rounding.
    with localcontext(Context(prec=60)) as ctx:
        ctx.traps[Inexact] = True
        if (ask - bid) * 10_000 > (ask + bid) * limits.max_half_spread_bps:
            raise PilotLimitError("PILOT_QUOTE_SPREAD")
    return PilotQuote(symbol, bid, ask, event.currency, event.source, as_of)


def _limits_valid(limits: PilotExecutionLimits) -> bool:
    try:
        return bool(
            limits.allowed_symbols
            and limits.allowed_quote_sources
            and (delayed_limits(limits) if DELAYED in limits.allowed_quote_sources
                 else 0 < limits.max_quote_age_seconds <= 10)
            and 0 <= limits.max_half_spread_bps <= 10
            and 0 <= limits.max_clock_skew_seconds <= 2
            and limits.max_clock_rtt_ms > 0
        )
    except Exception:
        return False


def _initial_clock(
    ib: Any,
    limits: PilotExecutionLimits,
    utc_now: Callable[[], datetime],
    monotonic: Callable[[], float],
    checks: PilotChecks | None,
) -> tuple[Any, PilotMarketDecision | None]:
    try:
        clock = _measure_clock(ib, limits, utc_now, monotonic, checks)
        if clock.exceeds_skew(limits):
            return clock, PilotMarketDecision("PILOT_CLOCK_SKEW", clock_offset=clock.offset)
    except Exception:
        return None, PilotMarketDecision("PILOT_CLOCK_INVALID")
    return clock, None


def _session_window(
    limits: PilotExecutionLimits, clock: Any
) -> tuple[Any, PilotMarketDecision | None]:
    try:
        if limits.calendar_version != version("pandas_market_calendars"):
            return None, PilotMarketDecision("PILOT_CALENDAR_INVALID")
        window, error = resolve_market_session(
            calendar_name="NYSE", timezone_name="America/New_York", now=clock.local
        )
        if error is not None:
            return None, PilotMarketDecision("PILOT_CALENDAR_INVALID")
        if window is None or not clock.in_session(window):
            return None, PilotMarketDecision("FUSE_SESSION_BLOCKED", clock_offset=clock.offset)
    except Exception:
        return None, PilotMarketDecision("PILOT_CALENDAR_INVALID")
    return window, None


def _advance_clock(
    clock: Any,
    limits: PilotExecutionLimits,
    window: Any,
    offset: Any,
    utc_now: Callable[[], datetime],
    monotonic: Callable[[], float],
) -> tuple[Any, PilotMarketDecision | None]:
    try:
        clock = clock.advance(_utc(utc_now()), monotonic())
        if clock.exceeds_skew(limits):
            return clock, PilotMarketDecision("PILOT_CLOCK_SKEW", clock_offset=offset)
        if not clock.in_session(window):
            return clock, PilotMarketDecision("FUSE_SESSION_BLOCKED", clock_offset=offset)
    except Exception:
        return None, PilotMarketDecision("PILOT_CLOCK_INVALID")
    return clock, None


def _recheck_quotes(
    clock: _ClockSample, window: MarketSessionWindow, limits: PilotExecutionLimits,
    monotonic: Callable[[], float], now: datetime, read_quote: Callable[[str], BrokerQuote],
) -> Mapping[str, PilotQuote]:
    """Validate one set of in-memory events against the same advanced broker interval."""
    current, decision = _advance_clock(clock, limits, window, clock.offset, lambda: now, monotonic)
    if decision is not None:
        raise PilotLimitError(decision.reason or "PILOT_CLOCK_INVALID")
    try:
        return MappingProxyType({
            symbol: _quote(symbol, read_quote(symbol), limits, window, current)
            for symbol in sorted(limits.allowed_symbols)
        })
    except PilotLimitError:
        raise
    except Exception:
        raise PilotLimitError("PILOT_QUOTE_INVALID") from None


def read_pilot_market(
    ib: Any,
    *,
    limits: PilotExecutionLimits,
    read_quote: Callable[[str], BrokerQuote],
    utc_now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    monotonic: Callable[[], float] = time.monotonic,
    checks: PilotChecks | None = None,
) -> PilotMarketDecision:
    """Apply the protected limits to the entire whitelist or return no prices.

    The caller supplies a read-only broker client with a bounded request
    timeout and the qualified event reader. No execution authority is granted.
    """
    if not _limits_valid(limits):
        return PilotMarketDecision("PILOT_APPROVAL_INVALID")

    clock, decision = _initial_clock(ib, limits, utc_now, monotonic, checks)
    if decision is not None:
        return decision
    offset = clock.offset

    window, decision = _session_window(limits, clock)
    if decision is not None:
        return decision

    try:
        events = {symbol: read_quote(symbol) for symbol in sorted(limits.allowed_symbols)}
    except Exception:
        return PilotMarketDecision("PILOT_QUOTE_UNAVAILABLE", clock_offset=offset)

    # Evaluate all events against the same interval after blocking reads.
    clock, decision = _advance_clock(clock, limits, window, offset, utc_now, monotonic)
    if decision is not None:
        return decision

    try:
        quotes = {
            symbol: _quote(symbol, event, limits, window, clock)
            for symbol, event in events.items()
        }
    except PilotLimitError as exc:
        return PilotMarketDecision(exc.code, clock_offset=offset)
    except Exception:
        return PilotMarketDecision("PILOT_QUOTE_INVALID", clock_offset=offset)

    recheck_quotes = partial(_recheck_quotes, clock, window, limits, monotonic)

    def sample_check(now: datetime) -> str | None:
        # Leave one second for the account refresh and confirming book before risking a loss sample.
        current, error = _advance_clock(clock, limits, window, offset, lambda: now, monotonic)
        if error is not None:
            return error.reason
        oldest = min(quote.as_of for quote in quotes.values())
        if _seconds(current.latest - oldest) + 1 > limits.max_quote_age_seconds:
            return "PILOT_QUOTE_TIME"
        for event in events.values():
            if event.source == DELAYED and (event.trade_time is None or
                    _seconds(current.latest - _utc(event.trade_time)) + 1 > _MAX_TRADE_AGE_SECONDS):
                return "PILOT_QUOTE_TIME"
        return None

    def recheck(now: datetime) -> str | None:
        # Registration and day roll recheck a snapshot after its streams have closed.
        try:
            recheck_quotes(now, events.__getitem__)
        except PilotLimitError as exc:
            return exc.code
        return None

    return PilotMarketDecision(
        None, MappingProxyType(quotes), offset, recheck, window.market_open, window.market_close, recheck_quotes,
        sample_check,
    )
