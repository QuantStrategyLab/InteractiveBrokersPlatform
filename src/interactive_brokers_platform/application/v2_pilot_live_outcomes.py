"""Broker outcome reconciliation for the strict pilot cycle: working, unknown and terminal orders."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any

from quant_platform_kit.common.execution_state import AccountSubmissionGrant, AccountSubmissionSession
from quant_platform_kit.common.models import ExecutionReport
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_reservations import (
    PilotFill, PilotOrderEvidence, PilotOrderReservation, PilotRecovery, PilotReservationGuard, PilotRiskFacts,
    PilotUnknownResolution,
)
from quant_platform_kit.risk.pilot_live_cap import exact_decimal

from .order_settlement import SettlementStore
from .v2_pilot_facts import OrderKeys
from .v2_pilot_rehearsal import PilotReconciliation


# QPK allows later observations only through the original session and consumed
# grant. Losing this reference on restart never authorizes a replacement grant.
@dataclass
class _WorkingAttempt:
    session: AccountSubmissionSession
    grant: AccountSubmissionGrant
    acknowledged_ids: frozenset[str]
    derived_total: tuple[Decimal, Decimal, Decimal] | None = None

    def gross(self, quantity: Decimal, price: Decimal) -> Decimal:
        # Only a locally calculated average can lose precision on the journal's
        # float round trip. Never substitute a snapshot for a broker price.
        if self.derived_total is not None:
            shares, average, total = self.derived_total
            if shares == quantity and average == price:
                return total
        return quantity * price


_WorkingAttempts = dict[str, _WorkingAttempt]
_REVIEW = "PILOT_RECONCILIATION_REQUIRED"


def _check_prior_fills(
    item: PilotOrderReservation, prior: dict, owner: _WorkingAttempt, fills: dict, persisted: tuple[PilotFill, ...],
    previous: Decimal,
) -> None:
    order = item.order
    history = {f.execution_id: f for f in persisted if f.order_key == order.order_key}
    if any(fills.get(eid) != old for eid, old in history.items()):
        raise PilotCapRejected(_REVIEW)
    # QPK retains disputed fills for turnover. Until it accepts a working
    # order, only the original acknowledgement identifies the partial fill.
    ids = owner.acknowledged_ids if item.working is None else history.keys()
    if not ids <= fills.keys():
        raise PilotCapRejected(_REVIEW)
    quantity = sum((fills[eid].quantity for eid in ids), Decimal(0))
    gross = sum((fills[eid].notional_usd for eid in ids), Decimal(0))
    price = exact_decimal(prior["observation"]["average_fill_price"], "price")
    if quantity != previous or gross != owner.gross(previous, price):
        raise PilotCapRejected(_REVIEW)


def _working_status(order, facts: PilotRiskFacts, filled: Decimal) -> str | None:
    remaining = next((o for o in facts.exposure.working if o.order_key == order.order_key), None)
    if filled == order.quantity:
        return "Filled" if remaining is None else None
    if (remaining is not None and remaining.quantity + filled == order.quantity
            and (remaining.symbol, remaining.side, remaining.limit_price) == (order.symbol, order.side, order.limit_price)):
        return "PartiallyFilled"
    return None


def _record_working(
    owner: _WorkingAttempt, order, prior: dict, fills: dict, filled: Decimal, status: str,
) -> None:
    gross = sum((f.notional_usd for f in fills.values()), Decimal(0))
    average = float(gross / filled)
    owner.session.require_writer_authority()
    owner.session.record_observation(owner.grant, ExecutionReport(
        order.symbol, order.side, float(order.quantity), status, float(filled), average,
        prior["observation"]["broker_order_id"],
    ))
    price = exact_decimal(average, "price")
    owner.derived_total = (filled, price, gross) if price * filled != gross else None


def _advance_working(
    item: PilotOrderReservation, facts: PilotRiskFacts, prior: dict, owners: _WorkingAttempts,
    persisted: tuple[PilotFill, ...],
) -> None:
    order = item.order
    owner = owners.get(prior["attempt_id"])
    if not facts.exposure.reconciled or not facts.loss.reconciled:
        return
    previous = exact_decimal(prior["filled_quantity"], "filled")
    if owner is None:
        if previous and item.working is None:
            raise PilotCapRejected(_REVIEW)
        return
    fills = {f.execution_id: f for f in facts.fills if f.order_key == order.order_key}
    filled = sum((f.quantity for f in fills.values()), Decimal(0))
    # Never replace the journal's price with the amount being checked for
    # the same shares. QPK retains the larger gross on a discrepancy.
    if filled < previous or filled > order.quantity:
        return
    if previous:
        _check_prior_fills(item, prior, owner, fills, persisted, previous)
    if filled == previous and filled < order.quantity:
        return
    status = _working_status(order, facts, filled)
    if status is not None:
        _record_working(owner, order, prior, fills, filled, status)


def _identity(row: Any) -> tuple[int, int, int, str]:
    return (getattr(row, "permId", 0), getattr(row, "clientId", 0),
            getattr(row, "orderId", 0), getattr(row, "orderRef", ""))


@dataclass
class _OrderBook:
    """Retain native identities from both snapshot reads before QPK normalization."""
    ib: Any
    keys: OrderKeys
    settlement: SettlementStore
    active: set[tuple[int, int, int, str]] = field(default_factory=set)
    executions: set[tuple[str, tuple[int, int, int, str], str, str]] = field(default_factory=set)

    def __getattr__(self, name):
        return getattr(self.ib, name)

    def __setattr__(self, name, value):
        if name in ("RequestTimeout", "RaiseRequestErrors"):
            setattr(self.ib, name, value)
        else:
            super().__setattr__(name, value)

    def _open(self, trades):
        for trade in trades:
            self.active.update((_identity(trade.order), _identity(trade.orderStatus)))
        return trades

    def reqAllOpenOrders(self):
        return self._open(self.ib.reqAllOpenOrders())

    def openTrades(self):
        return self._open(self.ib.openTrades())

    def reqExecutions(self, request):
        rows = self.ib.reqExecutions(request)
        for row in rows:
            ex = row.execution
            self.executions.add((ex.execId, _identity(ex), row.contract.symbol, ex.side))
        return rows

    def known_evidence(self, attempt_id, broker_id, item, facts, attempt):
        if broker_id and attempt["certainty"] == "TERMINAL":
            if _verified_identity(self, facts, attempt_id, item, attempt) is None:
                raise PilotCapRejected(_REVIEW)
        return PilotOrderEvidence(attempt_id, broker_id, item.order.order_key)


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


def _ack_conflict(
    book: _OrderBook, account: str, expected: tuple[int, int, int, str], ack: dict | None, ids: set[str],
) -> bool:
    return (not ack or not set(ack["execution_ids"]) <= ids
            or ack["account"] != account or ack["order_ref"] != expected[3]
            or not all(_consistent(identity, expected) for identity in ack["identities"])
            or any(_related(identity, expected) for identity in book.active))


def _execution_conflict(book: _OrderBook, expected: tuple[int, int, int, str], ids: set[str], order) -> bool:
    for eid, identity, symbol, side in book.executions:
        if _related(identity, expected) or eid in ids:
            if (identity != expected or eid not in ids
                    or symbol != order.symbol or side != ("BOT" if order.side == "buy" else "SLD")):
                return True
    return False


def _verified_identity(
    book: _OrderBook, facts: PilotRiskFacts, attempt_id: str, item: PilotOrderReservation, attempt: dict,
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
    ids = {f.execution_id for f in facts.fills if f.order_key == order.order_key}
    ack = store._read(attempt_id, "pilot_ack")
    if (_journal_conflict(store, item, attempt, expected, (pending, broker, permanent))
            or _ack_conflict(book, account, expected, ack, ids)
            or _execution_conflict(book, expected, ids, order)):
        return None
    return expected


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
            or status not in ("Filled", "Cancelled", "ApiCancelled", "Rejected", "rejected"))


def _callback_gross(
    ib, trade, expected: tuple[int, int, int, str], account: str, filled: Decimal,
) -> Decimal | None:
    """Return the gross filled amount from the one independent callback, or None on conflict."""
    perm, client, number, _ = expected
    status = trade.orderStatus.status
    callbacks = [t for t in ib.trades() if _matches_expected(t, expected) and t is not trade]
    if not (filled or callbacks):
        return Decimal(0)
    if len(callbacks) != 1:
        return None
    callback = callbacks[0].orderStatus
    if (callbacks[0].order.account != account or not _consistent(_identity(callbacks[0].order), expected)
            or (callback.permId, callback.clientId, callback.orderId) != (perm, client, number)
            or callback.status != status or callback.filled != filled
            or (status == "Filled" and callback.remaining != 0)):
        return None
    return filled * exact_decimal(callback.avgFillPrice, "price")


def _unknown_resolution(
    book: _OrderBook, facts: PilotRiskFacts, attempt_id: str, item: PilotOrderReservation, attempt: dict,
) -> PilotUnknownResolution | None:
    expected = _verified_identity(book, facts, attempt_id, item, attempt)
    if expected is None:
        return None
    _, client, number, _ = expected
    ib, account, order = book.ib, facts.exposure.account_id, item.order
    # A local Trade can still hold the reference we sent. Require the broker
    # to echo it on a unique completed order, including after a timeout.
    completed = _completed_orders(ib, expected)
    if len(completed) != 1:
        return None
    trade = completed[0]
    if _terminal_conflict(trade, expected, account, order):
        return None
    # ib_insync gives completed orders a default zero OrderStatus. Take the
    # explicit quantity and use only an independent orderStatus average.
    filled = exact_decimal(trade.order.filledQuantity, "filled")
    gross = _callback_gross(ib, trade, expected, account, filled)
    if gross is None:
        return None
    return PilotUnknownResolution(
        account, attempt_id, f"{client}:{number}", trade.orderStatus.status, filled, gross, trade.order.orderRef,
    )


def _observe_unknown(
    guard: PilotReservationGuard, facts: PilotRiskFacts, unknown: dict[str, PilotOrderReservation],
    book: _OrderBook, attempts: dict,
) -> None:
    resolution = None
    try:
        for attempt_id, item in unknown.items():
            resolution = _unknown_resolution(book, facts, attempt_id, item, attempts[attempt_id])
            if resolution is not None:
                break
    except Exception:
        # A missing terminal must not suppress provisional fills or loss latches.
        resolution = None
    decision = guard.observe_pilot_risk(facts=facts, resolution=resolution)
    if decision.reasons:
        raise PilotCapRejected(*decision.reasons)


def _broker_id_of(attempt: dict):
    observation = attempt.get("observation")
    return observation and observation["broker_order_id"]


def _foreign_broker_mapping(keys: OrderKeys, key, broker_id, mapped_unknown: bool) -> bool:
    # A missing receipt ID does not invalidate the trusted mapping
    # for provisional fills. It cannot by itself settle the order.
    return bool((broker_id or not mapped_unknown) and any(
        mapped == key and f"{client}:{number}" != broker_id for (_, client, number), mapped in keys.items()
    ))


def _scan_pending(guard: PilotReservationGuard, facts: PilotRiskFacts, owners: _WorkingAttempts, book: _OrderBook):
    """Classify bound reservations; on any failure still let QPK observe the loss facts."""
    try:
        state = guard.read_state()
        bound = {p.attempt_id: p for p in state.pending if p.attempt_id is not None}
        attempts = guard.session.read_state()["attempts"] if bound else {}
        outcomes = {}
        unknown = {}
        for attempt_id, item in bound.items():
            attempt = attempts.get(attempt_id, {})
            broker_id = _broker_id_of(attempt)
            if attempt.get("certainty") == "UNKNOWN" or "pilot_resolution" in attempt:
                unknown[attempt_id] = item
            else:
                outcomes[attempt_id] = book.known_evidence(attempt_id, broker_id, item, facts, attempt)
            if _foreign_broker_mapping(book.keys, item.order.order_key, broker_id, attempt_id in unknown):
                facts = replace(facts, exposure=replace(facts.exposure, reconciled=False))
        # QPK checks all quantities together, even when settling a single order.
        for attempt_id, item in bound.items():
            attempt = attempts.get(attempt_id)
            if attempt and attempt["certainty"] == "KNOWN_PENDING":
                _advance_working(item, facts, attempt, owners, state.fills)
    except Exception as exc:
        # Preserve QPK's loss observations even when the journal is unavailable.
        observation = guard.observe_pilot_risk(facts=facts)
        raise PilotCapRejected(*observation.reasons or (_REVIEW,)) from exc
    return state, bound, attempts, outcomes, unknown, facts


def _settle_bound(
    guard: PilotReservationGuard, facts: PilotRiskFacts, owners: _WorkingAttempts, book: _OrderBook,
    bound: dict, attempts: dict, outcomes: dict, unknown: dict,
):
    if unknown:
        _observe_unknown(guard, facts, unknown, book, attempts)
    for attempt_id, outcome in outcomes.items():
        guard.reconcile_submission(
            reservation_id=bound[attempt_id].reservation_id, facts=facts, outcome=outcome,
        )
    state = guard.read_state()
    for attempt_id in bound.keys() - {p.attempt_id for p in state.pending}:
        owners.pop(attempt_id, None)
    return state


def _recover_abandoned(
    guard: PilotReservationGuard, facts: PilotRiskFacts, state, bound: dict, keys: OrderKeys,
) -> PilotReconciliation:
    abandoned = [p for p in state.pending if p.attempt_id is None]
    if abandoned and len(abandoned) == len(state.pending) and all(
        p.created_at < facts.account.observed_at and p.order.order_key not in keys.values() for p in abandoned
    ) and facts.exposure.reconciled and not facts.exposure.working and facts.loss.reconciled:
        # The previous synchronous submit has ended. QPK rechecks writer
        # authority, exact reservation set, absence of grants and fills at CAS.
        decision = guard.recover(facts=facts, recovery=PilotRecovery(
            state.approval_id, state.trade_date, state.watermark,
            unsubmitted_reservation_ids=tuple(p.reservation_id for p in abandoned),
        ))
    elif not bound or abandoned:
        decision = guard.observe_pilot_risk(facts=facts)
    else:
        return PilotReconciliation(orders="matched", fills="matched")
    if decision.reasons:
        raise PilotCapRejected(*decision.reasons)
    if abandoned and decision.state.pending:
        return PilotReconciliation(orders="unresolved")
    return PilotReconciliation(orders="matched", fills="matched")


def _reconcile_pilot_orders(
    guard: PilotReservationGuard, facts: PilotRiskFacts, owners: _WorkingAttempts, book: _OrderBook,
) -> PilotReconciliation:
    state, bound, attempts, outcomes, unknown, facts = _scan_pending(guard, facts, owners, book)
    if bound:
        state = _settle_bound(guard, facts, owners, book, bound, attempts, outcomes, unknown)
    return _recover_abandoned(guard, facts, state, bound, book.keys)
