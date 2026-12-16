"""Broker-timestamped quotes on a dedicated, synchronous pilot IB session."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import math
from threading import Lock
import time
from typing import Any

from ib_insync import Stock
from quant_platform_kit.risk.pilot_execution_limits import PilotExecutionLimits, PilotLimitError
from quant_platform_kit.risk.pilot_live_cap import exact_decimal

from .v2_pilot_market import BrokerQuote


_STREAM_LOSS_CODES = frozenset({1100, 1101, 1300, 2103, 2105, 2157, 10197, 354, 10167})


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
        self.book: tuple[datetime, Decimal, Decimal] | None = None
        self.trade: tuple[datetime, Decimal] | None = None
        self.invalid = False

    def _record(self, method: str, req_id: int, fields: tuple[Any, ...]) -> None:
        if type(req_id) is not int:
            raise ValueError
        if method == "marketDataType":
            (kind,) = fields
            if type(kind) is not int or kind != 1:
                raise ValueError
            self.live.add(req_id)
        elif method == "tickString" and req_id == self.last_id:
            tick, value = fields
            if type(tick) is not int:
                raise ValueError
            if tick == 77:
                if req_id not in self.live:
                    raise ValueError
                self.trade = _trade(value)
        elif method == "tickByTickBidAsk" and req_id == self.bid_ask_id and req_id in self.live:
            seconds, bid, ask, *_ = fields
            bid = exact_decimal(bid, "bid")
            ask = exact_decimal(ask, "ask")
            if not 0 < bid <= ask:
                raise ValueError
            self.book = _instant(seconds), bid, ask
        else:
            raise ValueError

    def read(self, symbol: str, source: str) -> BrokerQuote:
        if self.invalid or self.book is None or self.trade is None:
            raise PilotLimitError("PILOT_QUOTE_UNAVAILABLE")
        event_time, bid, ask = self.book
        trade_time, trade = self.trade
        return BrokerQuote(symbol, "USD", "STK", source, 1, bid, ask, event_time, trade, trade_time)


def _intercept(
    requests: dict[int, _Capture], method: str, original: Callable[..., object],
) -> Callable[..., None]:
    def callback(req_id: int, *fields: Any) -> None:
        capture = requests.get(req_id)
        if capture is None:
            original(req_id, *fields)
            return
        # reqMktData also emits ordinary price and size ticks. They have no
        # broker timestamp and the SDK has no Ticker for these raw requests.
        if method in ("priceSizeTick", "tickSize"):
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


def _subscribe(ib: Any, stack: ExitStack, requests: dict[int, _Capture], contract: Stock) -> _Capture:
    # Bind both IDs before the first callback. The shared SDK Ticker
    # defaults to type 1 even without live confirmation.
    book, last = ib.client.getReqId(), ib.client.getReqId()
    if book == last or any(type(i) is not int or i < 0 or i in requests for i in (book, last)):
        raise PilotLimitError("PILOT_QUOTE_INVALID")
    capture = requests[book] = requests[last] = _Capture(book, last)
    _pace(contract.conId)
    stack.callback(ib.client.cancelTickByTickData, book)
    ib.client.reqTickByTickData(book, contract, "BidAsk", 0, False)
    stack.callback(ib.client.cancelMktData, last)
    ib.client.reqMktData(last, contract, "375", False, False, [])
    return capture


def _open(
    ib: Any, limits: PilotExecutionLimits, source: str, stack: ExitStack,
) -> Callable[[str], BrokerQuote]:
    if not limits.allowed_symbols or not _text(source) or source not in limits.allowed_quote_sources:
        raise PilotLimitError("PILOT_APPROVAL_INVALID")
    timeout = float(exact_decimal(ib.RequestTimeout, "timeout"))
    if not math.isfinite(timeout) or timeout <= 0:
        raise PilotLimitError("PILOT_QUOTE_UNAVAILABLE")
    pins = {s: contract_pin(limits, s) for s in sorted(limits.allowed_symbols)}
    requests: dict[int, _Capture] = {}
    invalidated = False

    def on_error(req_id: int, code: int, *_: Any) -> None:
        nonlocal invalidated
        if code != 1102 and (code in _STREAM_LOSS_CODES or req_id in requests):
            invalidated = True

    ib.errorEvent.connect(on_error)
    stack.callback(ib.errorEvent.disconnect, on_error)
    contracts = {s: qualify_pinned(ib, s, pin) for s, pin in pins.items()}
    for name in ("marketDataType", "tickByTickBidAsk", "tickString", "priceSizeTick", "tickSize"):
        original = getattr(ib.wrapper, name)
        if not callable(original):
            raise PilotLimitError("PILOT_QUOTE_UNAVAILABLE")
        stack.callback(setattr, ib.wrapper, name, original)
        setattr(ib.wrapper, name, _intercept(requests, name, original))

    ib.reqMarketDataType(1)
    deadline = time.monotonic() + timeout
    streams = {s: _subscribe(ib, stack, requests, contract) for s, contract in contracts.items()}
    stack.callback(streams.clear)

    def read_quote(symbol: str) -> BrokerQuote:
        if invalidated:
            raise PilotLimitError("PILOT_QUOTE_UNAVAILABLE")
        if symbol not in streams:
            raise PilotLimitError("PILOT_QUOTE_CONTRACT")
        check_contract(contracts[symbol], symbol, pins[symbol])
        return streams[symbol].read(symbol, source)

    while not invalidated and not any(stream.invalid for stream in streams.values()):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if all(stream.book and stream.trade for stream in streams.values()):
            return read_quote
        if not ib.waitOnUpdate(timeout=remaining):
            break
    raise PilotLimitError("PILOT_QUOTE_UNAVAILABLE")


@contextmanager
def build_quote_reader(
    ib: Any, *, limits: PilotExecutionLimits, source: str,
) -> Iterator[Callable[[str], BrokerQuote]]:
    """Open once, wait for initial live events, then serve only in-memory reads."""
    with ExitStack() as stack:
        try:
            reader = _open(ib, limits, source, stack)
        except PilotLimitError:
            raise
        except Exception:
            raise PilotLimitError("PILOT_QUOTE_UNAVAILABLE") from None
        yield reader
