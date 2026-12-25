"""Pilot quotes on a dedicated, synchronous pilot IB session."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import math
from threading import Lock
import time
from typing import Any

from ib_insync import Stock
from quant_platform_kit.common.observability_contracts import build_broker_heartbeat_observation
from quant_platform_kit.risk.pilot_execution_limits import PilotExecutionLimits, PilotLimitError, PilotQuote
from quant_platform_kit.risk.pilot_live_cap import exact_decimal

from .v2_pilot_config import DELAYED, DELAY_SECONDS, QUOTE_SOURCE, delayed_limits
from .v2_pilot_delayed import DelayedCapture, subscribe_delayed
from .v2_pilot_market import BrokerQuote


_STREAM_LOSS_CODES = frozenset({1100, 1101, 1300, 2103, 2105, 2157, 10197, 354, 10167})
# Standard retail IBKR accounts (100 market-data lines) allow 5 simultaneous
# tick-by-tick streams. Batching at 4 keeps peak concurrency safely below 5.
_MAX_CONCURRENT_TICK_BY_TICK = 4


@dataclass(frozen=True)
class ContractPin:
    con_id: int
    primary_exchange: str


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value.strip() == value


def contract_pin(limits: PilotExecutionLimits, symbol: str) -> ContractPin:
    entry = limits.execution_universe.get(symbol)
    if entry is None or symbol not in limits.allowed_symbols or not _text(symbol):
        raise PilotLimitError("PILOT_APPROVAL_INVALID")
    con_id, exchange = entry.get("con_id"), entry.get("primary_exchange")
    if type(con_id) is not int or con_id <= 0 or not isinstance(exchange, str) or not _text(exchange):
        raise PilotLimitError("PILOT_APPROVAL_INVALID")
    return ContractPin(con_id, exchange)


def check_contract(contract: Stock, symbol: str, pin: ContractPin) -> None:
    if (
        not isinstance(contract, Stock)
        or contract.symbol != symbol
        or contract.secType != "STK"
        or contract.currency != "USD"
        or type(contract.conId) is not int
        or contract.conId != pin.con_id
        or contract.primaryExchange != pin.primary_exchange
    ):
        raise PilotLimitError("PILOT_QUOTE_CONTRACT")


def qualify_pinned(ib: Any, symbol: str, pin: ContractPin) -> Stock:
    stock = Stock(symbol, "SMART", "USD", conId=pin.con_id, primaryExchange=pin.primary_exchange)
    try:
        contract, = ib.qualifyContracts(stock)
    except Exception:
        raise PilotLimitError("PILOT_QUOTE_CONTRACT") from None
    check_contract(contract, symbol, pin)
    return contract


def _instant(seconds: int) -> datetime:
    if type(seconds) is not int or seconds <= 0:
        raise ValueError
    return datetime.fromtimestamp(seconds, timezone.utc)


def _trade(value: str) -> tuple[datetime, Decimal]:
    # RTTradeVolume (generic tick 375) binds price and epoch milliseconds
    # in one event. Never pair a new timestamp with a cached last price.
    if not isinstance(value, str):
        raise ValueError
    price, _, millis, _, _, _ = value.split(";")
    trade = exact_decimal(Decimal(price), "trade")
    if trade <= 0 or not millis.isdecimal():
        raise ValueError
    seconds, remainder = divmod(int(millis), 1000)
    return _instant(seconds) + timedelta(milliseconds=remainder), trade


class _Capture:
    """Consume only our two raw request IDs, before ib_insync replaces time."""

    def __init__(self, bid_ask_id: int, last_id: int):
        self.bid_ask_id = bid_ask_id
        self.last_id = last_id
        self.live: set[int] = set()
        self.types: dict[int, int] = {}
        self.book: tuple[datetime, Decimal, Decimal] | None = None
        self.trade: tuple[datetime, Decimal] | None = None
        self.invalid = False

    def _record_trade(self, fields: tuple[Any, ...]) -> None:
        try:
            tick, value = fields
            if type(tick) is int and tick == 77 and self.last_id in self.live:
                self.trade = _trade(value)
        except (ValueError, TypeError, ArithmeticError, OSError):
            # A malformed diagnostic print says nothing about the BidAsk event.
            self.trade = None

    def _record(self, method: str, req_id: int, fields: tuple[Any, ...]) -> None:
        if type(req_id) is not int:
            raise ValueError
        if method == "marketDataType":
            (kind,) = fields
            if type(kind) is int:
                self.types[req_id] = kind
            if type(kind) is not int or kind != 1:
                raise ValueError
            self.live.add(req_id)
        elif method == "tickString" and req_id == self.last_id:
            self._record_trade(fields)
        elif method == "tickByTickBidAsk" and req_id == self.bid_ask_id and req_id in self.live:
            seconds, bid, ask, *_ = fields
            bid = exact_decimal(bid, "bid")
            ask = exact_decimal(ask, "ask")
            if not 0 < bid <= ask:
                raise ValueError
            self.book = _instant(seconds), bid, ask
        else:
            raise ValueError

    def ready(self) -> bool:
        return not self.invalid and self.book is not None and self.last_id in self.live

    def read(self, symbol: str) -> BrokerQuote:
        if not self.ready() or self.book is None:
            raise PilotLimitError("PILOT_QUOTE_UNAVAILABLE")
        event_time, bid, ask = self.book
        trade_time, trade = self.trade or (None, None)
        return BrokerQuote(symbol, "USD", "STK", QUOTE_SOURCE, 1, bid, ask, event_time, trade, trade_time)


_Stream = _Capture | DelayedCapture


@dataclass
class QuoteEvidence:
    """Diagnostics survive a failed open. Only an active, intact capture can attest health."""

    streams: dict[str, _Stream] = field(default_factory=dict)
    qualified: list[str] = field(default_factory=list)
    error_codes: list[int] = field(default_factory=list)
    active: bool = False
    invalidated: bool = False
    latency_ms: float = 0
    delayed: bool = False

    def healthy(self) -> bool:
        return self.active and not self.invalidated and bool(self.streams) and all(
            s.ready() for s in self.streams.values()
        )

    def heartbeat(self, now: datetime) -> dict[str, object]:
        if not self.healthy():
            return build_broker_heartbeat_observation("market_data", "failed", now)
        if self.delayed:
            # Opening waits for the first delayed values of every symbol. That wait has its own
            # deadline and says nothing about connection latency.
            return build_broker_heartbeat_observation("market_data", "ok", now)
        oldest = min(s.book[0] for s in self.streams.values() if isinstance(s, _Capture) and s.book)
        return build_broker_heartbeat_observation("market_data", "ok", oldest, self.latency_ms)

    def report(self, sampled: Mapping[str, PilotQuote]) -> dict[str, Any]:
        if self.delayed:
            return dict(
                source=DELAYED, market_data_type=3, delay_seconds=DELAY_SECONDS, open_ms=round(self.latency_ms) or None,
                qualified=list(self.qualified), error_codes=list(self.error_codes),
                streams={symbol: dict(**s.report(), sampled_at=sampled[symbol].as_of.isoformat()
                                      if symbol in sampled else None)
                         for symbol, s in self.streams.items() if isinstance(s, DelayedCapture)},
            )
        return dict(
            qualified=list(self.qualified), error_codes=list(self.error_codes),
            streams={symbol: dict(
                bid_ask_type=s.types.get(s.bid_ask_id), trade_type=s.types.get(s.last_id),
                sampled_at=sampled[symbol].as_of.isoformat() if symbol in sampled else None,
                last_callback_at=s.book[0].isoformat() if s.book else None,
                trade_time=s.trade[0].isoformat() if s.trade else None,
                invalid=s.invalid,
            ) for symbol, s in self.streams.items() if isinstance(s, _Capture)},
        )


def _intercept(
    requests: dict[int, _Stream],
    method: str,
    original: Callable[..., object],
) -> Callable[..., None]:
    def callback(req_id: int, *fields: Any) -> None:
        capture = requests.get(req_id)
        if capture is None:
            original(req_id, *fields)
            return
        if isinstance(capture, _Capture) and method in ("priceSizeTick", "tickSize"):
            return
        try:
            capture._record(method, req_id, fields)
        except (ValueError, TypeError, ArithmeticError, OSError):
            # The SDK may swallow exceptions. A bad tick or downgrade is
            # terminal for this cycle even if a good tick follows it.
            capture.invalid = True

    return callback


# The IB limit survives cancellation, failed opens and replacement sessions.
_last_request: dict[int, float] = {}
_pacing_lock = Lock()


def _pace(con_id: int) -> None:
    with _pacing_lock:
        now = time.monotonic()
        if con_id in _last_request and now - _last_request[con_id] < 15:
            raise PilotLimitError("PILOT_QUOTE_PACING")
        _last_request[con_id] = now


def wait_for_pacing(limits: PilotExecutionLimits, sleep: Callable[[float], None]) -> None:
    """Wait once before timing a recapture. _pace still rejects an early wake or a race."""
    with _pacing_lock:
        now = time.monotonic()
        due = max(_last_request.get(contract_pin(limits, s).con_id, now - 15) + 15
                  for s in limits.allowed_symbols)
    if due > now:
        sleep(min(15, due - now))


def live_batch(limits: PilotExecutionLimits, symbol: str, holdings: Mapping[str, Decimal]) -> tuple[str, ...]:
    if limits.allowed_quote_sources == {DELAYED}:
        return tuple(sorted(limits.allowed_symbols))
    priority = dict.fromkeys((symbol, *sorted(holdings), *sorted(limits.allowed_symbols)))
    return tuple(s for s in priority if s in limits.allowed_symbols)[:_MAX_CONCURRENT_TICK_BY_TICK]


def _subscribe(
    ib: Any,
    tbt_stack: ExitStack,
    mkt_stack: ExitStack,
    requests: dict[int, _Stream],
    contract: Stock,
) -> _Capture:
    # Bind both IDs before the first callback. The shared SDK Ticker
    # defaults to type 1 even without live confirmation.
    book, last = ib.client.getReqId(), ib.client.getReqId()
    if book == last or any(type(i) is not int or i < 0 or i in requests for i in (book, last)):
        raise PilotLimitError("PILOT_QUOTE_INVALID")
    capture = requests[book] = requests[last] = _Capture(book, last)
    _pace(contract.conId)
    tbt_stack.callback(ib.client.cancelTickByTickData, book)
    ib.client.reqTickByTickData(book, contract, "BidAsk", 0, False)
    mkt_stack.callback(ib.client.cancelMktData, last)
    ib.client.reqMktData(last, contract, "375", False, False, [])
    return capture


def _subscribe_batches(
    ib: Any,
    stack: ExitStack,
    requests: dict[int, _Stream],
    contracts: Mapping[str, Stock],
    live: tuple[str, ...],
    evidence: QuoteEvidence,
    deadline: float,
) -> None:
    if len(live) > _MAX_CONCURRENT_TICK_BY_TICK:
        raise PilotLimitError("PILOT_QUOTE_INVALID")
    items = [(s, c) for s, c in contracts.items() if s not in live]
    batches = [
        items[i : i + _MAX_CONCURRENT_TICK_BY_TICK]
        for i in range(0, len(items), _MAX_CONCURRENT_TICK_BY_TICK)
    ]
    if live:
        batches.append([(s, contracts[s]) for s in live])
    for idx, batch in enumerate(batches):
        is_last = idx == len(batches) - 1
        tbt_stack = stack if is_last else ExitStack()
        batch_captures: dict[str, _Capture] = {}
        try:
            for symbol, contract in batch:
                capture = _subscribe(ib, tbt_stack, stack, requests, contract)
                evidence.streams[symbol] = batch_captures[symbol] = capture
            _wait_for_ticks(ib, evidence, deadline, batch_captures)
        finally:
            if not is_last:
                tbt_stack.close()
                for capture in batch_captures.values():
                    requests.pop(capture.bid_ask_id, None)


def _open(
    ib: Any, limits: PilotExecutionLimits, timeout: float, stack: ExitStack, evidence: QuoteEvidence,
    live: tuple[str, ...],
) -> Callable[[str], BrokerQuote]:
    pins = {s: contract_pin(limits, s) for s in sorted(limits.allowed_symbols)}
    requests: dict[int, _Stream] = {}

    def on_error(req_id: int, code: int, *_: Any) -> None:
        if type(code) is int:
            evidence.error_codes.append(code)
        if evidence.delayed and code == 10167:
            return
        if code != 1102 and (code in _STREAM_LOSS_CODES or req_id in requests):
            evidence.invalidated = True

    ib.errorEvent.connect(on_error)
    stack.callback(ib.errorEvent.disconnect, on_error)
    contracts = {}
    for symbol, pin in pins.items():
        contracts[symbol] = qualify_pinned(ib, symbol, pin)
        evidence.qualified.append(symbol)
    hooks = ("marketDataType", "tickByTickBidAsk", "tickString", "priceSizeTick", "tickSize")
    for name in hooks:
        if evidence.delayed and name == "tickByTickBidAsk":
            continue
        original = getattr(ib.wrapper, name)
        if not callable(original):
            raise PilotLimitError("PILOT_QUOTE_UNAVAILABLE")
        stack.callback(setattr, ib.wrapper, name, original)
        setattr(ib.wrapper, name, _intercept(requests, name, original))

    ib.reqMarketDataType(3 if evidence.delayed else 1)
    deadline = time.monotonic() + timeout
    streams = evidence.streams
    if evidence.delayed:
        subscribe_delayed(ib, stack, requests, contracts, evidence)
        _wait_for_ticks(ib, evidence, deadline)
    else:
        _subscribe_batches(ib, stack, requests, contracts, live, evidence, deadline)

    def read_quote(symbol: str) -> BrokerQuote:
        if evidence.invalidated or not evidence.active or streams is not evidence.streams:
            raise PilotLimitError("PILOT_QUOTE_UNAVAILABLE")
        if evidence.delayed and any(s.invalid for s in streams.values()):
            raise PilotLimitError("PILOT_QUOTE_UNAVAILABLE")
        if symbol not in streams:
            raise PilotLimitError("PILOT_QUOTE_CONTRACT")
        check_contract(contracts[symbol], symbol, pins[symbol])
        return streams[symbol].read(symbol)

    return read_quote


def _wait_for_ticks(
    ib: Any,
    evidence: QuoteEvidence,
    deadline: float,
    targets: Mapping[str, _Stream] | None = None,
) -> None:
    streams = evidence.streams if targets is None else targets
    while not evidence.invalidated and not any(stream.invalid for stream in streams.values()):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if all(stream.ready() for stream in streams.values()):
            return
        if not ib.waitOnUpdate(timeout=remaining):
            break
    raise PilotLimitError("PILOT_QUOTE_UNAVAILABLE")


@contextmanager
def build_quote_reader(
    ib: Any, *, limits: PilotExecutionLimits, source: str, evidence: QuoteEvidence | None = None,
    live: tuple[str, ...] = (),
) -> Iterator[Callable[[str], BrokerQuote]]:
    """Open once, wait for initial events, then serve only in-memory reads."""
    if evidence is None:
        evidence = QuoteEvidence()
    evidence.delayed = source == DELAYED
    evidence.streams = {}
    evidence.qualified.clear()
    evidence.error_codes.clear()
    evidence.active = evidence.invalidated = False
    evidence.latency_ms = 0
    started = time.monotonic()
    with ExitStack() as stack:
        try:
            if not limits.allowed_symbols or limits.allowed_quote_sources != {source}:
                raise PilotLimitError("PILOT_APPROVAL_INVALID")
            if source != QUOTE_SOURCE and not delayed_limits(limits):
                raise PilotLimitError("PILOT_APPROVAL_INVALID")
            timeout = float(exact_decimal(ib.RequestTimeout, "timeout"))
            if not math.isfinite(timeout) or timeout <= 0:
                raise PilotLimitError("PILOT_QUOTE_UNAVAILABLE")
            reader = _open(ib, limits, timeout, stack, evidence, live)
        except PilotLimitError:
            raise
        except Exception:
            raise PilotLimitError("PILOT_QUOTE_UNAVAILABLE") from None
        evidence.latency_ms = (time.monotonic() - started) * 1000
        evidence.active = True
        try:
            yield reader
        finally:
            evidence.active = False
