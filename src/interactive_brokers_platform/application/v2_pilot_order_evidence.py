"""Order identity and terminal-evidence verdicts for strict pilot settlement."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from typing import TYPE_CHECKING, Any

from ib_insync import OrderStatus
from ib_insync.util import UNSET_DOUBLE
from quant_platform_kit.common.pilot_reservations import (
    PilotOrderReservation, PilotRiskFacts, PilotUnknownResolution,
)
from quant_platform_kit.risk.pilot_live_cap import exact_decimal

from .order_settlement import SettlementStore
from .v2_pilot_facts import OrderKeys, _ET, _recent_executions

if TYPE_CHECKING:
    from .v2_pilot_live_outcomes import _OrderBook


class _Verdict(Enum):
    """Settlement outcome. Every journal move and reservation release consumes this one result."""

    VERIFIED = "VERIFIED"
    INSUFFICIENT = "INSUFFICIENT"  # evidence incomplete: keep the full reservation and wait, no review stop
    CONFLICT = "CONFLICT"  # contradicting evidence: block outright, never fall back to a weaker proof


@dataclass(frozen=True)
class _Settlement:
    verdict: _Verdict
    resolution: PilotUnknownResolution | None = None  # terminal proof for QPK to settle from
    advance: str | None = None  # partial-fill status to journal through the original session


_WAIT = _Settlement(_Verdict.INSUFFICIENT)
_CONFLICT = _Settlement(_Verdict.CONFLICT)
_NOOP = _Settlement(_Verdict.VERIFIED)
_TERMINAL_STATUSES = ("Filled", "Cancelled", "ApiCancelled", "Rejected", "rejected")


def _identity(row: Any) -> tuple[int, int, int, str]:
    return (getattr(row, "permId", 0), getattr(row, "clientId", 0),
            getattr(row, "orderId", 0), getattr(row, "orderRef", ""))


def _session_evidence(ib, expected: tuple[int, int, int, str]) -> tuple[list, list]:
    """Separate completedOrder records cached at connect from independent statuses."""
    cached, callbacks = [], []
    for trade in ib.trades():
        if not _matches_expected(trade, expected):
            continue
        # Only Decoder.completedOrder decodes Order.filledQuantity and omits the API order ID.
        # Wrapper.completedOrder synthesizes this status even when connect later syncs fills.
        if (trade.order.orderId == 0 and trade.order.filledQuantity != UNSET_DOUBLE
                and trade.orderStatus == OrderStatus(status=trade.orderStatus.status)):
            cached.append(trade)
        else:
            callbacks.append(trade)
    return cached, callbacks


def _fill_average(gross: Decimal, quantity: Decimal) -> float:
    # Match QPK's journal conversion even inside its Inexact-trapping Decimal context.
    return float(Fraction(gross) / Fraction(quantity))


def _callback_price_matches(book: _OrderBook, attempt_id: str, price, filled: Decimal, gross: Decimal) -> bool:
    average = exact_decimal(price, "price")
    if Fraction(gross) / Fraction(filled) == average:
        return True
    # Only receipts with per-execution proof can tolerate a lossy float average.
    ack = book.settlement._read(attempt_id, "pilot_ack")
    return bool(ack and "executions" in ack and _fill_average(gross, filled) == float(average))


def _terminal_amount_matches(book: _OrderBook, attempt: dict, filled: Decimal, gross: Decimal) -> bool:
    saved = attempt.get("pilot_resolution")
    if saved is not None:
        return gross == Decimal(saved["filled_notional_usd"])
    price = attempt["observation"]["average_fill_price"]
    # An UNKNOWN receipt without a usable average still needs independent proof.
    return (not filled or price is None or price <= 0
            or _callback_price_matches(book, attempt["attempt_id"], price, filled, gross))


def _callbacks_conflict(
    book: _OrderBook, callbacks, expected: tuple[int, int, int, str], account: str, order, filled: Decimal, gross: Decimal,
    *, status: str | None = None,
) -> bool:
    """Any related SDK callback must agree with the account, identity, quantities and amount."""
    perm, client, number, _ = expected
    for trade in callbacks:
        callback = trade.orderStatus
        if (trade.order.account != account or not _consistent(_identity(trade.order), expected)
                or (callback.permId, callback.clientId, callback.orderId) != (perm, client, number)
                or (status is not None and callback.status != status)
                or callback.filled != filled or callback.remaining != order.quantity - filled
                or (filled and not _callback_price_matches(book, expected[3], callback.avgFillPrice, filled, gross))):
            return True
    return False


def _related(identity, expected):
    p, c, n, ref = identity
    perm, client, number, attempt_id = expected
    return p == perm or (c, n) == (client, number) or ref == attempt_id


def _consistent(identity, expected):
    p, c, n, ref = identity
    perm, client, number, attempt_id = expected
    return (p in (0, perm) and (c, n) in ((0, 0), (client, 0), (client, number))
            and ref in ("", attempt_id))


def _unique_identity(keys: OrderKeys, order_key) -> tuple[int, int, int] | None:
    identities = [identity for identity, key in keys.items() if key == order_key]
    if len(identities) != 1:
        return None
    perm, client, number = identities[0]
    if perm <= 0 or client < 0 or number <= 0 or any(
        other != identities[0] and (other[0] == perm or other[1:] == (client, number)) for other in keys
    ):
        return None
    return identities[0]


def _journal_conflict(
    store: SettlementStore, item: PilotOrderReservation, attempt: dict, expected: tuple[int, int, int, str],
    receipts: tuple[dict | None, dict | None, dict | None],
) -> bool:
    perm, client, number, attempt_id = expected
    pending, broker, permanent = receipts
    order = item.order
    return (not pending or pending["attempt_id"] != attempt_id or pending["client_id"] != client
            or (pending["symbol"], pending["side"], pending["quantity"]) != (order.symbol, order.side, order.quantity)
            or store._read(attempt_id, "not_submitted") is not None
            or (broker is not None and broker["order_id"] != str(number))
            or (permanent is not None and permanent["permanent_id"] != perm)
            or attempt["observation"]["broker_order_id"] not in (None, f"{client}:{number}"))


def _ack_fills_match(ack: dict, fills: dict) -> bool:
    ids = set(ack["execution_ids"])
    if not ids <= fills.keys():
        return False
    if "executions" in ack:
        executions = ack["executions"]
        if executions.keys() != ids:
            return False
        for eid, entry in executions.items():
            fill = fills[eid]
            # PilotFill carries gross, so compare the exact product without dividing or rounding.
            if (fill.quantity != Decimal(entry["quantity"])
                    or fill.notional_usd != fill.quantity * Decimal(entry["price"])):
                return False
    elif "filled_notional_usd" not in ack and "filled_quantity" not in ack:
        return True
    return (sum(fills[eid].quantity for eid in ids) == Decimal(ack["filled_quantity"])
            and sum(fills[eid].notional_usd for eid in ids) == Decimal(ack["filled_notional_usd"]))


def _ack_conflict(
    book: _OrderBook, account: str, expected: tuple[int, int, int, str], ack: dict | None, fills: dict,
    open_order: bool = False,
) -> bool:
    # A still-working order is legitimately open, but its references must be ours. A terminal one is not open.
    active = [identity for identity in book.active if _related(identity, expected)]
    return (not ack or not _ack_fills_match(ack, fills)
            or ack["account"] != account or ack["order_ref"] != expected[3]
            or not all(_consistent(identity, expected) for identity in ack["identities"])
            or (bool(active) and (not open_order or not all(_consistent(i, expected) for i in active)
                                  # An open order must carry exactly our reference; an empty one is not ours.
                                  or any(i[3] != expected[3] for i in book.active_orders if _related(i, expected)))))


def _execution_conflict(book: _OrderBook, expected: tuple[int, int, int, str], ids: set[str], order) -> bool:
    for eid, identity, symbol, side in book.executions:
        if _related(identity, expected) or eid in ids:
            if (identity != expected or eid not in ids
                    or symbol != order.symbol or side != ("BOT" if order.side == "buy" else "SLD")):
                return True
    return False


def _verified_identity(
    book: _OrderBook, facts: PilotRiskFacts, attempt_id: str, item: PilotOrderReservation, attempt: dict,
    *, open_order: bool = False,
) -> tuple[int, int, int, str] | None:
    """Require the submission, first receipt and native fills to identify one order."""
    store = book.settlement
    account = facts.exposure.account_id
    order = item.order
    identity = _unique_identity(book.keys, order.order_key)
    if identity is None:
        return None
    expected = (*identity, attempt_id)
    pending = store._read(attempt_id, "pending")
    broker = store._read(attempt_id, "broker")
    permanent = store._read(attempt_id, "permanent")
    fills = {f.execution_id: f for f in facts.fills if f.order_key == order.order_key}
    ack = store._read(attempt_id, "pilot_ack")
    if (_journal_conflict(store, item, attempt, expected, (pending, broker, permanent))
            or _ack_conflict(book, account, expected, ack, fills, open_order)
            or _execution_conflict(book, expected, set(fills), order)):
        return None
    return expected


def _identity_verdict(
    book: _OrderBook, facts: PilotRiskFacts, attempt_id: str, item: PilotOrderReservation, attempt: dict,
    *, open_order: bool,
):
    """The verified native identity, or INSUFFICIENT (no broker mapping yet) or CONFLICT."""
    if not any(key == item.order.order_key for key in book.keys.values()):
        return _Verdict.INSUFFICIENT
    expected = _verified_identity(book, facts, attempt_id, item, attempt, open_order=open_order)
    return _Verdict.CONFLICT if expected is None else expected


def _matches_expected(trade, expected: tuple[int, int, int, str]) -> bool:
    return _related(_identity(trade.order), expected) or _related(_identity(trade.orderStatus), expected)


def _completed_orders(ib, expected: tuple[int, int, int, str]) -> list:
    previous = ib.RaiseRequestErrors
    try:
        ib.RaiseRequestErrors = True
        return [t for t in ib.reqCompletedOrders(apiOnly=False) if _matches_expected(t, expected)]
    finally:
        ib.RaiseRequestErrors = previous


def _terminal_conflict(trade, expected: tuple[int, int, int, str], account: str, order) -> bool:
    perm, _, _, attempt_id = expected
    terminal, contract, status = trade.order, trade.contract, trade.orderStatus.status
    return (terminal.account != account or terminal.permId != perm or terminal.orderRef != attempt_id
            or not _consistent(_identity(terminal), expected) or not _consistent(_identity(trade.orderStatus), expected)
            or (contract.symbol, contract.secType, contract.currency) != (order.symbol, "STK", "USD")
            or terminal.action.lower() != order.side or terminal.totalQuantity != order.quantity
            or terminal.orderType != "LMT" or exact_decimal(terminal.lmtPrice, "limit") != order.limit_price
            or status not in _TERMINAL_STATUSES)


def _completion_conflict(completed, cached, expected, account, order) -> bool:
    """Require one fresh terminal and agreement with any copy from startup."""
    if len(completed) != 1:
        return True
    trade = completed[0]
    if _terminal_conflict(trade, expected, account, order):
        return True
    return any(_terminal_conflict(prior, expected, account, order)
               or prior.orderStatus.status != trade.orderStatus.status
               or prior.order.filledQuantity != trade.order.filledQuantity for prior in cached)


def _session_conflict(book: _OrderBook, expected, order, proof: PilotUnknownResolution, cached, callbacks) -> bool:
    """Compare native records with the terminal proof before the SDK can update them."""
    return (any(_terminal_conflict(t, expected, proof.account_id, order)
                or t.orderStatus.status != proof.status or t.order.filledQuantity != proof.filled_quantity
                for t in cached)
            or _callbacks_conflict(book, callbacks, expected, proof.account_id, order, proof.filled_quantity,
                                   proof.filled_notional_usd, status=proof.status))


def _unchanged_executions(book, facts, expected, order, fills):
    """Require the post-completion response and every SDK delivery to agree with the priced book."""
    account, day = facts.exposure.account_id, facts.exposure.trade_date
    start = datetime.combine(day - timedelta(days=1), time(20), _ET)
    rows = _recent_executions(book.ib, account, start)
    refreshed = {row.execution.execId for row in rows}
    if book.refresh_trades:
        refreshed.update(book.refresh_trades())
    for row in rows + tuple(book.ib.fills()):
        ex = row.execution
        identity = _identity(ex)
        if ex.execId not in fills and not _related(identity, expected):
            continue
        fill = fills.get(ex.execId)
        if (not fill or identity != expected or ex.acctNumber != account or row.contract.symbol != order.symbol
                or ex.side != ("BOT" if order.side == "buy" else "SLD") or ex.shares != fill.quantity
                or exact_decimal(ex.price, "price") * fill.quantity != fill.notional_usd):
            return False
    return fills.keys() <= refreshed


def _completed_verdict(
    book: _OrderBook, facts: PilotRiskFacts, item: PilotOrderReservation, expected: tuple[int, int, int, str],
    *, fallback: _Settlement = _WAIT, saved_proof: PilotUnknownResolution | None = None,
) -> _Settlement:
    """A known terminal ACK or a complete working-order fill can supply independent proof."""
    ib, account, order = book.ib, facts.exposure.account_id, item.order
    proof = saved_proof or fallback.resolution
    fills = {f.execution_id: f for f in facts.fills if f.order_key == order.order_key}
    try:
        completed = _completed_orders(ib, expected)
        if (completed or proof) and not _unchanged_executions(book, facts, expected, order, fills):
            return _WAIT
    except Exception:
        return _WAIT
    cached, callbacks = _session_evidence(ib, expected)
    if not completed:
        # Native statuses can change while reqCompletedOrders is waiting.
        if proof and _session_conflict(book, expected, order, proof, cached, callbacks):
            return _CONFLICT
        return _WAIT if cached else fallback
    if _completion_conflict(completed, cached, expected, account, order):
        return _CONFLICT
    return _priced_completion(book, completed[0], callbacks, expected, account, order, fills, proof)


def _priced_completion(book, trade, callbacks, expected, account, order, fills, proof) -> _Settlement:
    """Price the completed order from its exact executions."""
    # ib_insync gives completed orders a default zero OrderStatus.
    filled = exact_decimal(trade.order.filledQuantity, "filled")
    if proof and (trade.orderStatus.status != proof.status or filled != proof.filled_quantity):
        return _CONFLICT
    callbacks = [t for t in callbacks if t is not trade]
    if sum(f.quantity for f in fills.values()) != filled:
        return _WAIT
    gross = sum((f.notional_usd for f in fills.values()), Decimal(0))
    if len(callbacks) > 1 or _callbacks_conflict(book, callbacks, expected, account, order, filled, gross,
                                                  status=trade.orderStatus.status):
        return _CONFLICT
    _, client, number, attempt_id = expected
    return _Settlement(_Verdict.VERIFIED, PilotUnknownResolution(
        account, attempt_id, f"{client}:{number}", trade.orderStatus.status, filled, gross, trade.order.orderRef,
    ))
