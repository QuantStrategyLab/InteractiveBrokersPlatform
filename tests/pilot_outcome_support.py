"""Shared helpers for pilot live outcome tests (unknown, terminal and fill settlement)."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

from quant_platform_kit.common.session_guarded_execution_port import (
    SessionGuardRejected,
)

from interactive_brokers_platform.application.v2_pilot_live_factory import PilotPlan
from interactive_brokers_platform.entrypoints.v2_pilot_live import run_pilot_live
from tests.test_v2_pilot_facts import DAY, fill, trade
from tests.test_v2_pre_submit_guard import PILOT_ACCOUNT


def _broker_book(live, quantity, price: float = 50, *, prices=None):
    from ib_insync import Position, Stock

    [item] = live.risk.read_state().pending
    live.runtime = replace(live.runtime, read_order_keys=lambda: {(21, 1, 7): item.order.order_key})
    live.plan = replace(live.plan, orders=())
    ib = live.ib
    prices = prices or [price] * quantity
    ib.executions = [fill(eid=f"fill-{i}", price=p, fee=0) for i, p in enumerate(prices)]
    for row in ib.executions:
        row.execution.acctNumber = PILOT_ACCOUNT
        row.execution.orderRef = item.attempt_id
    ib.positions = [Position(PILOT_ACCOUNT, Stock("QLD", "SMART", "USD"), quantity, price)]
    ib.values["TotalCashValue"].value = str(1000 - sum(Decimal(str(p)) for p in prices))
    ib.active = []
    total = int(item.order.quantity)
    if quantity < total:
        working = trade("BUY")
        working.order.account, working.order.totalQuantity = PILOT_ACCOUNT, total
        working.order.orderRef = item.attempt_id
        working.order.lmtPrice = float(item.order.limit_price)
        working.orderStatus.filled, working.orderStatus.remaining = quantity, total - quantity
        ib.active = [working]

def _unknown_submission(live, fault):
    original = live.ib.placeOrder

    def uncertain(*args):
        placed = original(*args)
        if fault in ("incomplete", "permanent", "ack-different", "fill-0"):
            # The terminal quantity agrees with the later fills. Only the average is missing.
            placed.orderStatus.status = "Filled"
            placed.orderStatus.filled = 2
            if fault == "permanent":
                placed.order.permId = 22
            if fault in ("ack-different", "fill-0"):
                placed.fills = [SimpleNamespace(execution=SimpleNamespace(execId=fault, shares=1, price=50))]
            return placed
        if fault == "guard_after_place":
            raise SessionGuardRejected("late")
        raise TimeoutError() if fault == "timeout" else ConnectionError()

    live.ib.placeOrder = uncertain
    receipt = run_pilot_live(signal_date=DAY - timedelta(days=1), runtime=live.runtime)
    assert receipt.status == "unknown" and receipt.reasons == ("PILOT_RECONCILIATION_REQUIRED",)
    assert receipt.evidence and receipt.evidence.submitted == receipt.evidence.unresolved == 1
    [item] = live.risk.read_state().pending
    assert live.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "UNKNOWN"
    assert live.ib.writes[0][1].orderRef == item.attempt_id
    return item

def _terminal_book(live, item, quantity=2):
    from ib_insync import LimitOrder, OrderStatus, Stock, Trade

    _broker_book(live, quantity)
    live.ib.active = []
    status = "Filled" if quantity == 2 else "Cancelled"
    # Completed orders carry the broker's reference and quantity, but the SDK
    # leaves the average price on the separate orderStatus callback.
    order = LimitOrder("BUY", 2, 50, account=PILOT_ACCOUNT, permId=21, orderRef=item.attempt_id,
                       filledQuantity=quantity, tif="DAY")
    completed = Trade(Stock("QLD", "SMART", "USD"), order, OrderStatus(status=status))
    callback = OrderStatus(orderId=7, clientId=1, permId=21, status=status, filled=quantity,
                           remaining=2 - quantity, avgFillPrice=50 if quantity else 0)
    live.ib.reqCompletedOrders = lambda apiOnly: [completed]
    contract, submitted = live.ib.writes[0]
    live.ib.trades = lambda: [Trade(contract, submitted, callback)]
    return completed, callback

def _assert_unknown_blocks_new_signal(live, item, filled):
    weights = {"QLD": Decimal("0.2" if filled else "0.1")}
    live.plan = PilotPlan(weights, weights, True, (), (live.order,))
    # The first claim was for yesterday. A new date would otherwise allow a new buy.
    qualified = live.ib.qualified
    receipt = live.run()
    assert receipt.status == "blocked" and "PILOT_RECONCILIATION_REQUIRED" in receipt.reasons
    state = live.risk.read_state()
    assert state.review_required and state.pending == (item,) and not state.fills
    assert live.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "UNKNOWN"
    assert len(live.ib.writes) == 1 and live.ib.qualified == qualified

def _partial_ack(live, initial_ack):
    original = live.ib.placeOrder

    def partial(*args):
        placed = original(*args)
        placed.orderStatus = SimpleNamespace(status="PartiallyFilled", filled=1, avgFillPrice=49.9)
        if initial_ack is not None:
            placed.fills = [SimpleNamespace(execution=SimpleNamespace(execId=initial_ack, shares=1, price=49.9))]
        return placed

    live.ib.placeOrder = partial
