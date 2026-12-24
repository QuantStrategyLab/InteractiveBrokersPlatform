"""Streaming IB delayed books, one raw market data request per contract."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError
from quant_platform_kit.risk.pilot_live_cap import exact_decimal

from .v2_pilot_config import DELAYED, DELAY_SECONDS
from .v2_pilot_market import BrokerQuote


class DelayedCapture:
    def __init__(self):
        self.kind: int | None = None
        self.bid: Decimal | None = None
        self.ask: Decimal | None = None
        self.received: datetime | None = None
        self.trade_time: datetime | None = None
        self.invalid = False

    def _record(self, method, req_id, fields):
        if type(req_id) is not int:
            raise ValueError
        if method == "marketDataType":
            kind, = fields
            if type(kind) is not int:
                raise ValueError
            self.kind = kind
            if kind != 3:
                raise ValueError
        elif method == "priceSizeTick":
            tick, value, _ = fields
            # Other price fields are unused and may hold broker placeholders.
            if tick in (66, 67):
                price = exact_decimal(value, "price")
                if tick == 66:
                    self.bid = price
                else:
                    self.ask = price
                self.received = datetime.now(timezone.utc)
        elif method == "tickString":
            tick, value = fields
            # ib_insync 0.9.86 drops delayed last timestamps.
            if tick == 88:
                if not isinstance(value, str) or not value.isdecimal() or int(value) <= 0:
                    raise ValueError
                self.trade_time = datetime.fromtimestamp(int(value), timezone.utc)

    def ready(self) -> bool:
        return (not self.invalid and self.kind == 3 and self.trade_time is not None
                and self.bid is not None and self.bid > 0 and self.ask is not None and self.ask > 0)

    def read(self, symbol: str) -> BrokerQuote:
        if not self.ready() or self.received is None or self.bid is None:
            raise PilotLimitError("PILOT_QUOTE_UNAVAILABLE")
        event = self.received - timedelta(seconds=DELAY_SECONDS)
        return BrokerQuote(symbol, "USD", "STK", DELAYED, 3, self.bid, self.ask, event, trade_time=self.trade_time)

    def report(self):
        return dict(bid_ask_type=self.kind, trade_type=self.kind, invalid=self.invalid,
                    last_callback_at=self.received.isoformat() if self.received else None,
                    trade_time=self.trade_time.isoformat() if self.trade_time else None)


def subscribe_delayed(ib, stack, requests, contracts, evidence):
    for symbol, contract in contracts.items():
        req_id = ib.client.getReqId()
        if type(req_id) is not int or req_id < 0 or req_id in requests:
            raise PilotLimitError("PILOT_QUOTE_INVALID")
        requests[req_id] = evidence.streams[symbol] = DelayedCapture()
        stack.callback(ib.client.cancelMktData, req_id)
        ib.client.reqMktData(req_id, contract, "", False, False, [])
