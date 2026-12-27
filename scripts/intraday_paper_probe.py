"""Standalone PAPER probe. Keep each JSON receipt for same-session cleanup."""

import argparse
import json
import logging
import math
import re
import secrets
import time
from copy import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from ib_insync import IB, Future, LimitOrder, MarketOrder, OrderStatus, Stock, util

NY = ZoneInfo("America/New_York")
CLIENT = 16503
RESTING = {"PreSubmitted", "Submitted"}


class Stop(Exception):
    pass


def require(ok, reason):
    if not ok:
        raise Stop(reason)


def gat(when):
    return when.astimezone(timezone.utc).strftime("%Y%m%d-%H:%M:%S")


class Probe:
    def __init__(self, args):
        self.args = args
        self.ib = None
        self.verified = False
        if args.step == "cleanup":
            self.data = json.loads(args.output.read_text())
        else:
            self.data = dict(step=args.step, run="i3-" + secrets.token_hex(8), orders=[], errors=[])
            with args.output.open("x") as f:
                json.dump(self.data, f)
        self.orders = self.data["orders"]
        require(re.fullmatch(r"i3-[0-9a-f]{16}", self.data["run"]) and all(
            r["ref"] == f"{self.data['run']}-{i}" and r["qty"] in (1, 2)
            for i, r in enumerate(self.orders)), "invalid receipt")

    def save(self):
        path = self.args.output
        tmp = path.with_name(path.name + "." + secrets.token_hex(6))
        with tmp.open("x") as f:
            f.write(json.dumps(self.data, indent=2, allow_nan=False) + "\n")
        tmp.replace(path)

    def connect(self):
        a = self.args
        self.verified = False
        require(a.port not in (4001, 7496) and a.account.startswith("DU"), "PAPER only")
        self.ib = ib = IB()
        ib.RequestTimeout = 18
        ib.RaiseRequestErrors = True
        ib.TimezoneTWS = ZoneInfo(a.zone).key
        ib.errorEvent += lambda req, code, *_: self.data["errors"].append(code)
        ib.connect(a.host, a.port, clientId=CLIENT, readonly=True)
        require(ib.managedAccounts() == [a.account], "expected exactly one matching PAPER account")
        self.verified = True

    def matches_time(self, value, when):
        if value == gat(when):
            return True
        if not value:
            return False
        parsed = util.parseIBDatetime(value)
        if not parsed.tzinfo:
            parsed = parsed.replace(tzinfo=ZoneInfo(self.args.zone))
        return parsed == when

    def reconnect(self, seconds=1):
        self.ib.disconnect()
        time.sleep(seconds)
        self.connect()

    def snapshot(self):
        trades = self.ib.reqAllOpenOrders()
        positions = [p for p in self.ib.reqPositions() if p.position]
        return positions, trades

    def own(self, trade):
        o = trade.order
        return (o.clientId == CLIENT and o.account == self.args.account
                and trade.contract.conId == self.stock.conId and o.orderId > 0
                and any(o.orderRef == r["ref"] and o.action == r["side"]
                        and o.orderType == r["type"] and o.totalQuantity == r["qty"]
                        and o.permId == r.get("permId", o.permId) for r in self.orders))

    def send(self, order):
        order.account = self.args.account
        order.orderRef = f"{self.data['run']}-{len(self.orders)}"
        self.orders.append(dict(ref=order.orderRef, side=order.action, type=order.orderType,
                                qty=order.totalQuantity))
        self.save()  # Persist the identity before the first possible socket write.
        return self.ib.placeOrder(self.stock, order)

    def check_order(self, r, t):
        o = t.order
        require(o.account == self.args.account and t.contract.conId == self.stock.conId
                and o.permId > 0 and o.permId == r.get("permId", o.permId)
                and o.orderType == r["type"] and o.action == r["side"], "order mismatch")

    def fills_of(self, r, o, fills):
        executions = [f.execution for f in fills if f.execution.permId == o.permId]
        side = "BOT" if o.action == "BUY" else "SLD"
        require(all(x.clientId == CLIENT and x.acctNumber == self.args.account
                    and x.orderRef == r["ref"] and x.side == side for x in executions), "execution mismatch")
        return executions

    @staticmethod
    def final(r, o, status, qty):
        """Status, broker quantity and executions must tell the same story."""
        if status not in OrderStatus.DoneStates or qty > r["qty"]:
            return False
        if status == "Filled" and qty != r["qty"]:
            return False
        if o.action == "SELL" and status != "Filled" and o.filledQuantity != qty:
            return False
        return o.filledQuantity in (util.UNSET_DOUBLE, qty)

    def net_filled(self, done, fills):
        """Signed quantity of all own orders, or None while any of them is not final."""
        net = 0
        for r in self.orders:
            matches = [t for t in done if t.order.orderRef == r["ref"]]
            if not matches:
                return None
            t, = matches
            o, status = t.order, t.orderStatus.status
            self.check_order(r, t)
            executions = self.fills_of(r, o, fills)
            qty = sum(x.shares for x in executions)
            r.update(status=status, filled=qty, permId=o.permId, final_qty=o.totalQuantity,
                     final_gat=o.goodAfterTime, times=[x.time.isoformat() for x in executions])
            if not self.final(r, o, status, qty):
                return None
            net += qty if o.action == "BUY" else -qty
        return net

    def holds(self, positions, qty):
        return (len(positions) == 1 and positions[0].account == self.args.account
                and positions[0].contract.conId == self.stock.conId and positions[0].position == qty)

    def settled(self):
        """Wait for terminal broker evidence, then reconcile fills against fresh positions."""
        for _ in range(15):
            self.ib.sleep(0.5)
            done = self.ib.reqCompletedOrders(apiOnly=True)
            net = self.net_filled(done, self.ib.reqExecutions())
            if net is None:
                continue
            positions, trades = self.snapshot()
            if trades:
                continue
            if net == 0 and not positions:
                return 0
            if net in (1, 2) and self.holds(positions, net):
                return net
        raise Stop("unconfirmed order, fills or position")

    def now(self):
        return self.ib.reqCurrentTime().astimezone(NY)

    def session(self):
        now = self.now()
        require(any(s.start <= now < s.end for s in self.hours) and (now.hour, now.minute) < (15, 55),
                "outside permitted regular hours")
        return now

    def cleanup(self):
        _, trades = self.snapshot()
        require(all(self.own(t) for t in trades), "unrelated order")
        for t in trades:
            self.session()
            if not t.isDone():
                self.ib.cancelOrder(t.order)
        qty = self.settled()
        if qty:
            self.session()
            self.send(MarketOrder("SELL", qty, tif="DAY"))
            require(self.settled() == 0, "cleanup incomplete")

    def entry(self):
        self.ib.reqMarketDataType(3)
        ticker, = self.ib.reqTickers(self.stock)
        price = next((p for p in (ticker.ask, ticker.last, ticker.close)
                      if math.isfinite(p) and p > 0), None)
        require(price is not None, "no quote")
        limit = self.data["limit"] = min(150, round(price * 1.08, 2))
        require(self.snapshot() == ([], []), "account no longer empty")
        now = self.session()
        require(now < now.replace(hour=15, minute=30, second=0)
                and any(s.start <= now and now + timedelta(minutes=5) < s.end for s in self.hours),
                "too late for entry")
        if self.args.step == "d":
            require(any(s.start <= now and now.replace(hour=15, minute=59) < s.end
                        for s in self.hours), "requires full session")
        self.send(LimitOrder("BUY", 2, limit, tif="IOC"))
        if self.args.step == "f":
            self.reconnect()
        qty = self.settled()
        require(qty, "IOC did not fill")
        return qty

    def rest_exit(self, qty, target):
        """Send the timed exit, then prove from a fresh connection that it rests."""
        trade = self.send(MarketOrder("SELL", qty, tif="DAY", goodAfterTime=gat(target)))
        for _ in range(40):
            self.ib.sleep(0.25)
            if trade.isDone() or trade.orderStatus.status in RESTING and trade.order.permId:
                break
        r = self.orders[-1]
        r["accepted"] = trade.orderStatus.status
        require(r["accepted"] in RESTING and trade.order.permId > 0, "timed exit not accepted")
        r["permId"] = trade.order.permId
        self.save()
        self.reconnect()
        positions, trades = self.snapshot()
        require(len(trades) == 1 and self.own(trades[0]) and trades[0].order.orderRef == r["ref"]
                and trades[0].order.orderId == trade.order.orderId, "exit missing or changed")
        resting = trades[0]
        o = resting.order
        r.update(resting=resting.orderStatus.status, resting_gat=o.goodAfterTime)
        require(r["resting"] in RESTING and self.matches_time(o.goodAfterTime, target)
                and self.holds(positions, qty), "exit not resting for full position")
        return resting

    def move_exit(self, resting, target):
        """Change only the activation time, unless the exit is already active."""
        r = self.orders[-1]
        now = self.session()
        r["change_at"] = now.isoformat()
        r["change_sent"] = bool(now < target and self.own(resting) and resting.orderStatus.status in RESTING
                                and not resting.orderStatus.filled and not resting.fills)
        if r["change_sent"]:
            changed = copy(resting.order)
            changed.goodAfterTime = gat(now)
            self.ib.placeOrder(self.stock, changed)
        return now

    def check_exit(self, qty, target, moved_at):
        r = self.orders[-1]
        require(self.settled() == 0, "exit incomplete")
        offsets = r["offset_seconds"] = [(datetime.fromisoformat(t) - target).total_seconds() for t in r["times"]]
        require(r["final_qty"] == qty and r["status"] == "Filled", "exit changed")
        if moved_at is None:
            require(all(0 <= dt < 5 for dt in offsets), "offline fill timing unconfirmed")
            return
        earliest = (moved_at - target).total_seconds()
        require(r["change_sent"] and all(earliest <= dt < 0 for dt in offsets), "activation race, review fill")
        require(self.matches_time(r["final_gat"], moved_at), "changed activation not confirmed")

    def timed(self, qty):
        step = self.args.step
        now = self.session()
        target = now.replace(hour=15, minute=58, second=0) if step == "d" else now + timedelta(seconds=60)
        self.data["target"] = target.isoformat()
        resting = self.rest_exit(qty, target)
        left = (target - self.now()).total_seconds()
        require(left > 5, "activation too close")
        if step == "b":
            self.cleanup()
        elif step == "d":
            self.save()
            # Reconnect no earlier than target + 5s, using the broker clock above.
            self.reconnect(left + 5)
            self.orders[-1]["reconnected_at"] = self.now().isoformat()
            self.check_exit(qty, target, None)
        else:
            if step == "e":
                self.ib.sleep(left - 3)
            self.check_exit(qty, target, self.move_exit(resting, target))

    def margin(self):
        now = self.now()
        contracts = self.ib.reqContractDetails(Future("MNQ", exchange="CME", currency="USD"))
        d = min((d for d in contracts if d.contract.lastTradeDateOrContractMonth > now.strftime("%Y%m%d")),
                key=lambda d: d.contract.lastTradeDateOrContractMonth)
        c = d.contract
        info = self.data["mnq"] = dict(conId=c.conId, multiplier=c.multiplier, tick=d.minTick,
                                       last_trade=c.lastTradeDateOrContractMonth, shy="not testable",
                                       cash_short="not testable", observed=now.isoformat(),
                                       session="day" if any(s.start <= now < s.end for s in self.hours)
                                       else "outside US equity hours")
        state = self.ib.whatIfOrder(c, MarketOrder("BUY", 1, account=self.args.account, whatIf=True))
        for name in ("initMarginChange", "maintMarginChange"):
            value = float(getattr(state, name))
            require(math.isfinite(value) and abs(value) < util.UNSET_DOUBLE, "margin unavailable")
            info[name] = value

    def run(self):
        self.connect()
        if self.args.step != "cleanup":
            require(self.snapshot() == ([], []), "account not empty")
        details, = self.ib.reqContractDetails(Stock("TQQQ", "SMART", "USD"))
        self.stock = details.contract
        require(self.stock.symbol == "TQQQ" and self.stock.secType == "STK"
                and self.stock.currency == "USD" and self.stock.conId > 0, "unexpected stock")
        self.stock.exchange = "SMART"
        self.hours = details.liquidSessions()
        if self.args.step == "g":
            self.margin()
        elif self.args.step == "cleanup":
            self.cleanup()
        else:
            qty = self.entry()
            if self.args.step in ("a", "f"):
                self.cleanup()
            else:
                self.timed(qty)
        require(self.snapshot() == ([], []), "account not flat")

    def remaining(self):
        if self.verified:
            try:
                if not self.ib.isConnected():
                    self.reconnect()
                positions, trades = self.snapshot()
                shares = sum(p.position for p in positions if p.contract.symbol == "TQQQ")
                own = [f"{t.order.action} {t.order.totalQuantity} filled={t.orderStatus.filled} {t.orderStatus.status}"
                       for t in trades if self.orders and self.own(t)]
                return f"TQQQ={shares} positions={len(positions)} open={len(trades)} own={own}"
            except Exception:
                pass
        return "positions and orders UNKNOWN"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=[*"abcdefg", "cleanup"])
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--account", required=True)
    parser.add_argument("--zone", default="America/New_York", help="Gateway login time zone")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    logging.disable(logging.CRITICAL)  # SDK messages can contain account and connection details.
    try:
        probe = Probe(args)
    except Exception:
        print("STOP: check receipt path (new file per step, existing file for cleanup)")
        return 1
    result = "flat"
    try:
        probe.run()
    except (Exception, KeyboardInterrupt) as exc:
        result = str(exc) if isinstance(exc, Stop) else type(exc).__name__
        left = probe.remaining()
        probe.data["remaining"] = left
        print(f"STOP: {result} | {left} | inspect PAPER, run cleanup with same receipt if exposed")
    finally:
        if probe.ib:
            probe.ib.disconnect()
    probe.data["cleanup_result" if args.step == "cleanup" else "result"] = result
    probe.save()
    if args.step == "g" and "mnq" in probe.data:
        info = probe.data["mnq"]
        print("step | result | session | conId | initial | maintenance")
        print("g", result, info["session"], info["conId"], info.get("initMarginChange", "?"),
              info.get("maintMarginChange", "?"), sep=" | ")
        return int(result != "flat")
    print("step | result | side | status | filled")
    for row in probe.orders or [{}]:
        print(args.step, result, row.get("side", "-"), row.get("status", "?"),
              row.get("filled", "?"), sep=" | ")
    return int(result != "flat")


if __name__ == "__main__":
    raise SystemExit(main())
