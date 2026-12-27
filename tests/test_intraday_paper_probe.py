import json
import logging
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from eventkit import Event
from ib_insync import (
    ContractDetails, Execution, Future, MarketOrder, OrderState, OrderStatus, Position,
    Stock, Ticker, Trade,
)

from scripts import intraday_paper_probe as probe


ACCOUNT = "DU_TEST"
STOCK = Stock("TQQQ", "SMART", "USD", conId=101)


class Broker:
    def __init__(self):
        self.now = datetime(2026, 12, 29, 10, 0, tzinfo=probe.NY)
        self.accounts = [ACCOUNT]
        self.clients = []
        self.shares = 0
        self.entry_qty = 2
        self.quote = 45
        self.sent = []
        self.open = []
        self.done = []
        self.fills = []
        self.cancelled = []
        self.cancel_fill = 0
        self.pending_cancel = False
        self.mode = ""
        self.events = []
        self.what_if = []
        self.path = None

    def call(self, step, *args):
        return probe.main([step, "--host", "private-endpoint", "--port", "4002",
                           "--account", ACCOUNT, "--output", str(self.path), *args])

    def receipt(self):
        return json.loads(self.path.read_text())

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)
        if self.open:
            trade = self.open[0]
            if self.pending_cancel:
                if self.mode != "cancel_stuck":
                    self.finish(trade, self.cancel_fill)
                    self.pending_cancel = False
            elif trade.order.goodAfterTime and trade.order.goodAfterTime <= probe.gat(self.now):
                self.events.append("activation")
                self.finish(trade, trade.order.totalQuantity)
                if self.mode != "late":
                    self.fills[-1].execution.time = datetime.strptime(
                        trade.order.goodAfterTime, "%Y%m%d-%H:%M:%S"
                    ).replace(tzinfo=probe.timezone.utc)

    def finish(self, trade, shares):
        o = trade.order
        if shares:
            self.shares += shares if o.action == "BUY" else -shares
            assert 0 <= self.shares <= 2
            ex = Execution(permId=o.permId, orderRef=o.orderRef, time=self.now.replace(microsecond=0),
                           clientId=o.clientId, acctNumber=o.account, shares=shares,
                           side="BOT" if o.action == "BUY" else "SLD")
            self.fills.append(SimpleNamespace(execution=ex))
        o.filledQuantity = shares
        trade.orderStatus.status = "Filled" if shares == o.totalQuantity else "Cancelled"
        trade.orderStatus.filled = shares
        self.open.remove(trade)
        self.done.append(trade)
        self.events.append(trade.orderStatus.status)


class Connection:
    def __init__(self, broker):
        self.b = broker
        self.errorEvent = Event()
        self.connected = False

    def connect(self, host, port, clientId, readonly):
        if self.b.clients and self.b.mode == "offline":
            raise ConnectionError("private-endpoint")
        self.b.clients.append(clientId)
        self.connected = True
        self.b.events.append("connect")

    def managedAccounts(self):
        if len(self.b.clients) > 1 and self.b.mode == "changed_account":
            return ["DU_OTHER"]
        return self.b.accounts

    def disconnect(self):
        self.connected = False
        self.b.events.append("disconnect")

    def isConnected(self):
        return self.connected

    def reqCurrentTime(self):
        return self.b.now.replace(microsecond=0)

    def reqAllOpenOrders(self):
        self.b.events.append("snapshot")
        if self.b.open and self.b.mode == "wrong_target":
            self.b.open[0].order.goodAfterTime = probe.gat(self.b.now)
        return self.b.open.copy()

    def reqPositions(self):
        return [Position(ACCOUNT, STOCK, self.b.shares, 0)] if self.b.shares else []

    def reqCompletedOrders(self, apiOnly):
        assert apiOnly
        return self.b.done

    def reqExecutions(self):
        return self.b.fills

    def reqContractDetails(self, contract):
        if contract.symbol == "TQQQ":
            return [ContractDetails(contract=deepcopy(STOCK), timeZoneId="US/Eastern",
                                    liquidHours="20261229:0930-20261229:1600")]
        assert contract.symbol == "MNQ" and contract.exchange == "CME"
        return [ContractDetails(contract=Future("MNQ", expiry, "CME", multiplier="2",
                                                conId=idx), minTick=0.25)
                for idx, expiry in enumerate(["20261218", "20270618", "20270319"], 1)]

    def whatIfOrder(self, contract, order):
        self.b.what_if.append((contract, order))
        return OrderState(initMarginChange="123", maintMarginChange="100", equityWithLoanAfter="private")

    def reqMarketDataType(self, mode):
        assert mode == 3

    def reqTickers(self, stock):
        return [Ticker(last=self.b.quote)]

    def sleep(self, seconds):
        self.b.advance(seconds)
        if seconds > 5 and self.b.mode == "partial_exit":
            self.b.open[0].orderStatus.filled = 1

    def placeOrder(self, contract, order):
        b = self.b
        assert contract == STOCK and order.account == ACCOUNT and 0 < order.totalQuantity <= 2
        assert b.receipt()["orders"][-1]["ref"] == order.orderRef
        if order.orderId:
            t, = b.open
            assert {k for k, v in vars(order).items() if v != getattr(t.order, k)} == {"goodAfterTime"}
            b.events.append("change")
            b.sent.append(deepcopy(order))
            if b.mode == "already_active":
                b.advance(4)
                self.errorEvent.emit(order.orderId, 104, "private", contract)
                return t
            if b.mode != "no_confirmation":
                t.order = order
            b.finish(t, order.totalQuantity)
            if b.mode == "wrong_identity":
                order.permId += 1
            return t
        assert not b.open
        order.orderId = len(b.sent) + 1
        order.permId = order.orderId + 100
        order.clientId = probe.CLIENT
        b.sent.append(deepcopy(order))
        b.events.append(order.action)
        t = Trade(contract, order, OrderStatus(status="PreSubmitted"))
        b.open.append(t)
        if order.action == "BUY":
            assert order.tif == "IOC" and order.orderType == "LMT" and order.totalQuantity == 2
            b.finish(t, b.entry_qty)
        elif not order.goodAfterTime:
            assert order.totalQuantity == b.shares
            b.finish(t, b.shares)
        elif b.mode in ("lost", "offline"):
            self.disconnect()
            raise ConnectionError("private-endpoint")
        elif b.mode == "rejected":
            self.errorEvent.emit(order.orderId, 201, ACCOUNT, contract)
            b.finish(t, 0)
        return t

    def cancelOrder(self, order):
        self.b.events.append("cancel")
        self.b.cancelled.append(order.orderRef)
        self.b.pending_cancel = True


@pytest.fixture
def broker(tmp_path, monkeypatch):
    b = Broker()
    b.path = tmp_path / "receipt.json"
    monkeypatch.setattr(probe, "IB", lambda: Connection(b))
    monkeypatch.setattr(probe, "time", SimpleNamespace(sleep=b.advance))
    disabled = logging.root.manager.disable
    yield b
    logging.disable(disabled)


@pytest.mark.parametrize("args,accounts", [
    (["--port", "4001"], [ACCOUNT]), (["--port", "7496"], [ACCOUNT]),
    (["--account", "U_TEST"], ["U_TEST"]), ([], []), ([], ["U_TEST"]),
    ([], ["DU_OTHER"]), ([], [ACCOUNT, "DU_OTHER"]),
])
def test_refuses_before_requests(broker, args, accounts):
    broker.accounts = accounts
    assert broker.call("a", *args) == 1
    assert "snapshot" not in broker.events and not broker.sent
    if args:
        assert not broker.clients


@pytest.mark.parametrize("holding", [True, False])
def test_nonempty(broker, holding):
    if holding:
        broker.shares = 1
    else:
        broker.open.append(Trade(STOCK, MarketOrder("SELL", 1)))
    assert broker.call("b") == 1
    assert not broker.sent and not broker.cancelled


@pytest.mark.parametrize("step", list("abcdef"))
@pytest.mark.parametrize("qty", [1, 2])
def test_probe(broker, step, qty, capsys):
    broker.entry_qty = qty
    assert broker.call(step) == 0
    receipt = broker.receipt()
    output = capsys.readouterr().out + broker.path.read_text()
    assert ACCOUNT not in output and "private" not in output
    assert not broker.shares and not broker.open
    assert receipt["orders"][0]["filled"] == qty
    assert receipt["orders"][0]["status"] == ("Cancelled" if qty == 1 else "Filled")
    assert broker.sent[1].totalQuantity == qty
    assert broker.sent[1].orderType == "MKT"
    assert broker.sent[0].lmtPrice == 48.6
    if step in "bcdef":
        assert broker.clients == [probe.CLIENT] * (3 if step == "d" else 2)
    if step == "b":
        assert receipt["orders"][1]["resting"] == "PreSubmitted"
        assert broker.cancelled == [broker.sent[1].orderRef]
        assert broker.events.index("cancel") < broker.events.index("Cancelled", broker.events.index("cancel"))
    if step in "ce":
        assert broker.sent[1].permId == broker.sent[2].permId
        assert receipt["orders"][1]["offset_seconds"][0] == (-3 if step == "e" else -59)
    if step == "d":
        idx = broker.events.index("activation")
        assert broker.events[idx - 1:idx + 3] == ["disconnect", "activation", "Filled", "connect"]
        assert receipt["orders"][1]["offset_seconds"] == [0]
    if step == "f":
        idx = broker.events.index("BUY")
        assert broker.events[idx + 2:idx + 4] == ["disconnect", "connect"]


@pytest.mark.parametrize("hour", [10, 19])
def test_margin(broker, hour):
    broker.now = broker.now.replace(hour=hour)
    assert broker.call("g") == 0
    assert not broker.sent and not broker.cancelled
    (contract, order), = broker.what_if
    assert order.whatIf and contract.symbol == "MNQ"
    info = broker.receipt()["mnq"]
    assert info["conId"] == 3 and info["last_trade"] == "20270319"
    assert info["tick"] == 0.25 and info["multiplier"] == "2"
    assert info["initMarginChange"] == 123 and info["maintMarginChange"] == 100
    assert info["shy"] == "not testable" and "private" not in broker.path.read_text()
    assert (info["session"] == "day") == (hour == 10)


@pytest.mark.parametrize("mode", ["rejected", "wrong_identity", "changed_account", "already_active",
                                  "no_confirmation", "wrong_target", "partial_exit"])
def test_no_fallback_exit(broker, mode):
    broker.mode = mode
    assert broker.call("e") == 1
    assert not broker.cancelled
    assert len({o.orderRef for o in broker.sent if o.action == "SELL"}) == 1
    if mode == "already_active":
        assert broker.receipt()["errors"] == [104]
        assert not broker.shares
    if mode in ("wrong_target", "partial_exit"):
        assert "change" not in broker.events
    if mode == "no_confirmation":
        assert broker.receipt()["result"] == "changed activation not confirmed"
    if mode == "rejected":
        assert broker.receipt()["errors"] == [201]
        assert broker.call("cleanup") == 0
        assert not broker.shares


@pytest.mark.parametrize("late_fill", [0, 1, 2])
def test_lost_cancel_race(broker, late_fill, capsys):
    broker.mode = "lost"
    assert broker.call("c") == 1
    line = capsys.readouterr().out.splitlines()[0]
    assert "TQQQ=2" in line and "SELL 2" in line and "cleanup" in line
    broker.cancel_fill = late_fill
    assert broker.call("cleanup") == 0
    assert broker.cancelled == [broker.sent[1].orderRef]
    assert [o.totalQuantity for o in broker.sent[2:]] == ([2 - late_fill] if late_fill < 2 else [])
    assert broker.call("cleanup") == 0
    assert not broker.shares and not broker.open


@pytest.mark.parametrize("fault", ["cancel_stuck", "ref", "client", "position", "missing", "fills"])
def test_cleanup_fails_closed(broker, fault):
    broker.mode = "lost"
    assert broker.call("c") == 1
    broker.mode = fault
    if fault == "ref":
        broker.open[0].order.orderRef += "x"
    elif fault == "client":
        broker.open[0].order.clientId += 1
    elif fault == "position":
        broker.shares = 1
    elif fault == "missing":
        broker.open.clear()
    elif fault == "fills":
        broker.fills.clear()
    assert broker.call("cleanup") == 1
    assert len(broker.sent) == 2
    if fault in ("ref", "client"):
        assert not broker.cancelled


def test_price_cap_no_fill(broker):
    broker.quote = 250
    broker.entry_qty = 0
    assert broker.call("a") == 1
    assert len(broker.sent) == 1 and broker.sent[0].lmtPrice == 150
    assert broker.receipt()["orders"][0]["filled"] == 0


def test_unreachable_broker_and_late_cleanup(broker, capsys):
    broker.mode = "offline"
    assert broker.call("d") == 1
    assert "UNKNOWN" in capsys.readouterr().out
    broker.mode = ""
    broker.now = broker.now.replace(hour=15, minute=55)
    assert broker.call("cleanup") == 1
    assert not broker.cancelled and len(broker.sent) == 2


def test_receipt_reuse_refused(broker):
    assert broker.call("a") == 0
    previous = broker.receipt()
    assert broker.call("a") == 1
    assert previous == broker.receipt() and len(broker.sent) == 2


def test_missing_cancel_quantity(broker):
    broker.mode = "lost"
    assert broker.call("b") == 1
    broker.finish(broker.open[0], 0)
    broker.done[-1].order.filledQuantity = probe.util.UNSET_DOUBLE
    assert broker.call("cleanup") == 1
    assert len(broker.sent) == 2


def test_fill_at_reconnect_is_inconclusive(broker):
    broker.mode = "late"
    assert broker.call("d") == 1
    assert broker.receipt()["result"] == "offline fill timing unconfirmed"
    assert broker.receipt()["orders"][1]["offset_seconds"] == [5]
    assert not broker.open and not broker.shares


@pytest.mark.parametrize("hour,minute", [(9, 20), (15, 30), (16, 10)])
def test_entry_time(broker, hour, minute):
    broker.now = broker.now.replace(hour=hour, minute=minute)
    assert broker.call("a") == 1
    assert not broker.sent
