"""Broker-timestamped quotes on a dedicated, synchronous pilot IB session."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import math
import time
from typing import Any

from ib_insync import Stock
from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError
from quant_platform_kit.risk.pilot_live_cap import exact_decimal

from .v2_pilot_market import BrokerQuote


@dataclass(frozen=True)
class ContractPin:
    con_id: int
    primary_exchange: str


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value.strip() == value


def _check_contract(contract: Any, symbol: str, pin: ContractPin) -> None:
    if (
        contract.symbol != symbol
        or contract.secType != "STK"
        or contract.currency != "USD"
        or type(contract.conId) is not int
        or contract.conId != pin.con_id
        or contract.primaryExchange != pin.primary_exchange
    ):
        raise PilotLimitError("PILOT_QUOTE_CONTRACT")


def _instant(seconds: int) -> datetime:
    if type(seconds) is not int or seconds <= 0:
        raise ValueError
    return datetime.fromtimestamp(seconds, timezone.utc)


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
        elif req_id not in self.live:
            raise ValueError
        elif method == "tickByTickBidAsk" and req_id == self.bid_ask_id:
            seconds, bid, ask, *_ = fields
            bid = exact_decimal(bid, "bid")
            ask = exact_decimal(ask, "ask")
            if not 0 < bid <= ask:
                raise ValueError
            self.book = _instant(seconds), bid, ask
        elif method == "tickByTickAllLast" and req_id == self.last_id:
            kind, seconds, price, *_ = fields
            price = exact_decimal(price, "trade")
            if type(kind) is not int or kind != 1 or price <= 0:
                raise ValueError
            self.trade = _instant(seconds), price
        else:
            raise ValueError

    def intercept(self, method: str, original: Callable[..., object]) -> Callable[..., None]:
        def callback(req_id: int, *fields: Any) -> None:
            if req_id not in (self.bid_ask_id, self.last_id):
                original(req_id, *fields)
                return
            try:
                self._record(method, req_id, fields)
            except (ValueError, TypeError, ArithmeticError, OSError):
                # The SDK can swallow callback exceptions. A downgrade or a bad
                # tick invalidates this read even if a good tick follows it.
                self.invalid = True

        return callback

    def wait(self, ib: Any, deadline: float, symbol: str, source: str) -> BrokerQuote:
        while not self.invalid:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if self.book is not None and self.trade is not None:
                event_time, bid, ask = self.book
                trade_time, trade = self.trade
                return BrokerQuote(
                    symbol, "USD", "STK", source, 1, bid, ask, event_time, trade, trade_time
                )
            if not ib.waitOnUpdate(timeout=remaining):
                break
        raise PilotLimitError("PILOT_QUOTE_UNAVAILABLE")


def _subscribe(ib: Any, contract: Stock, symbol: str, source: str, timeout: float) -> BrokerQuote:
    # Use the client directly so the request IDs are bound before the first
    # callback. A shared Ticker defaults to type 1 even without confirmation.
    book, last = ib.client.getReqId(), ib.client.getReqId()
    if book == last or any(type(i) is not int or i < 0 for i in (book, last)):
        raise PilotLimitError("PILOT_QUOTE_INVALID")
    capture = _Capture(book, last)
    deadline = time.monotonic() + timeout
    with ExitStack() as stack:
        for name in ("marketDataType", "tickByTickBidAsk", "tickByTickAllLast"):
            original = getattr(ib.wrapper, name)
            if not callable(original):
                raise PilotLimitError("PILOT_QUOTE_UNAVAILABLE")
            stack.callback(setattr, ib.wrapper, name, original)
            setattr(ib.wrapper, name, capture.intercept(name, original))
        for req_id, tick_type in ((book, "BidAsk"), (last, "Last")):
            stack.callback(ib.client.cancelTickByTickData, req_id)
            ib.client.reqTickByTickData(req_id, contract, tick_type, 0, False)
        return capture.wait(ib, deadline, symbol, source)


def build_quote_reader(
    ib: Any, *, contracts: Mapping[str, ContractPin], source: str
) -> Callable[[str], BrokerQuote]:
    """Bind verified approval inputs once. Each read needs fresh live evidence.

    The session must confirm type 1 for each tick stream via marketDataType.
    A type report on a separate market-data subscription cannot attest either.
    The market gate checks age, session, spread and source after all reads.
    """
    pins = dict(contracts)
    if not pins or not _text(source):
        raise PilotLimitError("PILOT_APPROVAL_INVALID")
    for symbol, pin in pins.items():
        if (
            not _text(symbol) or not isinstance(pin, ContractPin)
            or type(pin.con_id) is not int or pin.con_id <= 0 or not _text(pin.primary_exchange)
        ):
            raise PilotLimitError("PILOT_APPROVAL_INVALID")

    def read_quote(symbol: str) -> BrokerQuote:
        pin = pins.get(symbol)
        if pin is None:
            raise PilotLimitError("PILOT_QUOTE_CONTRACT")
        timeout = float(exact_decimal(ib.RequestTimeout, "timeout"))
        if not math.isfinite(timeout) or timeout <= 0:
            raise PilotLimitError("PILOT_QUOTE_UNAVAILABLE")
        contract, = ib.qualifyContracts(Stock(symbol, "SMART", "USD"))
        _check_contract(contract, symbol, pin)
        ib.reqMarketDataType(1)
        result = _subscribe(ib, contract, symbol, source, timeout)
        _check_contract(contract, symbol, pin)
        return result

    return read_quote
