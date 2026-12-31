"""Broker outcome reconciliation for the strict pilot cycle: working, unknown and terminal orders."""

from __future__ import annotations

from collections.abc import Callable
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
from .v2_pilot_order_evidence import (
    _CONFLICT, _NOOP, _TERMINAL_STATUSES, _WAIT, _Settlement, _Verdict, _callbacks_conflict, _completed_verdict,
    _fill_average, _identity, _identity_verdict, _session_conflict, _session_evidence, _terminal_amount_matches,
    _unique_identity, _verified_identity,
)
from .v2_pilot_run_lease import PilotSession
from .v2_pilot_rehearsal import PilotReconciliation


# QPK allows later observations only through the original session and consumed
# grant. Losing this reference on restart never authorizes a replacement grant.
@dataclass
class _WorkingAttempt:
    session: PilotSession
    grant: AccountSubmissionGrant


_WorkingAttempts = dict[str, _WorkingAttempt]
_REVIEW = "PILOT_RECONCILIATION_REQUIRED"
# One working pilot order at a time: no grant or submission while an earlier attempt is not terminal.
_OPEN = "PILOT_WORKING_ORDER_OPEN"


class _SettlementConflict(PilotCapRejected):
    """Contradicting broker evidence: a real stop that needs review, unlike waiting."""


def _working_status(order, facts: PilotRiskFacts, filled: Decimal) -> str | None:
    remaining = next((o for o in facts.exposure.working if o.order_key == order.order_key), None)
    if filled == order.quantity:
        return "Filled" if remaining is None else None
    if (remaining is not None and remaining.quantity + filled == order.quantity
            and (remaining.symbol, remaining.side, remaining.limit_price) == (order.symbol, order.side, order.limit_price)):
        return "PartiallyFilled"
    return None


def _apply_advance(
    current: AccountSubmissionSession, item: PilotOrderReservation, facts: PilotRiskFacts, prior: dict, owner: _WorkingAttempt,
) -> None:
    order = item.order
    fills = {f.execution_id: f for f in facts.fills if f.order_key == order.order_key}
    filled = sum((f.quantity for f in fills.values()), Decimal(0))
    gross = sum((f.notional_usd for f in fills.values()), Decimal(0))
    owner.session.record_partial(current, owner.grant, ExecutionReport(
        order.symbol, order.side, float(order.quantity), "PartiallyFilled", float(filled), _fill_average(gross, filled),
        prior["observation"]["broker_order_id"],
    ))


def _prior_conflict(
    book: _OrderBook, item: PilotOrderReservation, attempt: dict, fills: dict,
    persisted: tuple[PilotFill, ...], previous: Decimal,
) -> bool:
    if not previous:
        return False
    history = {f.execution_id: f for f in persisted if f.order_key == item.order.order_key}
    if any(fills.get(eid) != old for eid, old in history.items()):
        return True
    ids = history.keys()
    if item.working is None:
        ack = book.settlement._read(attempt["attempt_id"], "pilot_ack")
        if not ack or not set(ack["execution_ids"]) <= fills.keys():
            return True
        ids = ack["execution_ids"]
        if "executions" in ack and Decimal(ack["filled_quantity"]) < previous:
            # Status can lead execDetails. Its average covers only that quantity.
            if sum(f.quantity for f in fills.values()) > previous:
                return False
            ids = fills.keys()
    gross = sum((fills[eid].notional_usd for eid in ids), Decimal(0))
    return (sum(fills[eid].quantity for eid in ids) != previous
            or _fill_average(gross, previous) != attempt["observation"]["average_fill_price"])


def _judge_open(
    book: _OrderBook, facts: PilotRiskFacts, attempt_id: str, item: PilotOrderReservation, attempt: dict,
    filled: Decimal, previous: Decimal,
) -> _Settlement:
    """A still-open order may only move to PartiallyFilled, after the same identity proof as a terminal one."""
    identity = _identity_verdict(book, facts, attempt_id, item, attempt, open_order=True)
    if identity is _Verdict.CONFLICT:
        return _CONFLICT
    if filled == previous:
        return _NOOP
    if identity is _Verdict.INSUFFICIENT or filled == item.order.quantity:
        return _WAIT
    if _working_status(item.order, facts, filled) != "PartiallyFilled":
        return _CONFLICT
    return _Settlement(_Verdict.VERIFIED, advance="PartiallyFilled")


def _full_fill(facts: PilotRiskFacts, attempt_id: str, item: PilotOrderReservation, identity,
               filled: Decimal, gross: Decimal) -> _Settlement:
    """The de-duplicated cumulative fill equals the order exactly and no related order is open."""
    if filled != item.order.quantity:
        return _WAIT
    _, client, number, _ = identity
    return _Settlement(_Verdict.VERIFIED, PilotUnknownResolution(
        facts.exposure.account_id, attempt_id, f"{client}:{number}", "Filled", filled, gross, attempt_id,
    ))


def _judge_closed(
    book: _OrderBook, facts: PilotRiskFacts, attempt_id: str, item: PilotOrderReservation, attempt: dict,
    fills: dict, filled: Decimal,
) -> _Settlement:
    identity = _identity_verdict(book, facts, attempt_id, item, attempt, open_order=False)
    if isinstance(identity, _Verdict):
        return _Settlement(identity)
    gross = sum((f.notional_usd for f in fills.values()), Decimal(0))
    # Every related callback is checked before choosing the proof source, so no fallback can skip a conflict.
    cached, callbacks = _session_evidence(book.ib, identity)
    full_fill = _full_fill(facts, attempt_id, item, identity, filled, gross)
    if full_fill.resolution:
        if _session_conflict(book, identity, item.order, full_fill.resolution, cached, callbacks):
            return _CONFLICT
    elif _callbacks_conflict(book, callbacks, identity, facts.exposure.account_id, item.order, filled, gross):
        return _CONFLICT
    terminal = _completed_verdict(book, facts, item, identity, fallback=full_fill)
    if terminal.resolution and not _proof_backed(facts, item, terminal.resolution):
        return _CONFLICT
    return terminal


def _judge_working(
    book: _OrderBook, facts: PilotRiskFacts, attempt_id: str, item: PilotOrderReservation, attempt: dict,
    persisted: tuple[PilotFill, ...],
) -> _Settlement:
    """One verdict for a dispatched, non-terminal order from the journal and independent broker facts."""
    order = item.order
    if not facts.exposure.reconciled or not facts.loss.reconciled:
        return _WAIT
    fills = {f.execution_id: f for f in facts.fills if f.order_key == order.order_key}
    filled = sum((f.quantity for f in fills.values()), Decimal(0))
    previous = exact_decimal(attempt["filled_quantity"], "filled")
    if (filled < previous or filled > order.quantity
            or _prior_conflict(book, item, attempt, fills, persisted, previous)):
        return _CONFLICT
    if any(o.order_key == order.order_key for o in facts.exposure.working):
        return _judge_open(book, facts, attempt_id, item, attempt, filled, previous)
    return _judge_closed(book, facts, attempt_id, item, attempt, fills, filled)


@dataclass
class _OrderBook:
    """Retain native identities from both snapshot reads before QPK normalization."""
    ib: Any
    keys: OrderKeys
    settlement: SettlementStore
    refresh_trades: Callable[[], set[str]] | None = None
    read_pending: Callable | None = None
    fill_in_flight: bool = False
    after_download: Callable | None = None
    open_trades: tuple[Any, ...] = ()
    active: set[tuple[int, int, int, str]] = field(default_factory=set)
    active_orders: set[tuple[int, int, int, str]] = field(default_factory=set)
    executions: set[tuple[str, tuple[int, int, int, str], str, str]] = field(default_factory=set)

    def __getattr__(self, name):
        return getattr(self.ib, name)

    def __setattr__(self, name, value):
        if name in ("RequestTimeout", "RaiseRequestErrors"):
            setattr(self.ib, name, value)
        else:
            super().__setattr__(name, value)

    def forward_fill(self, book, again):
        if len(self.active_orders) != 1 or not book[2].keys() < again[2].keys():
            return False
        pending = self.read_pending() if self.read_pending else ()
        if len(pending) != 1:
            return False
        item, = pending
        identity, = self.active_orders
        if identity[:3] != _unique_identity(self.keys, item.order.order_key) or identity[3] != item.attempt_id:
            return False
        self.fill_in_flight = self._progress(book, again, item.order, identity)
        return self.fill_in_flight

    @staticmethod
    def _progress(book, again, original, identity):
        positions, working, executions = book
        after, remaining, refreshed = again
        if working.keys() != {original.order_key}:
            return False
        order, filled, _ = working[original.order_key]
        if replace(order, quantity=order.quantity + filled, notional_bound=original.notional_bound) != original:
            return False
        if any(refreshed[eid] != row for eid, row in executions.items()):
            return False
        added = [refreshed[eid] for eid in refreshed.keys() - executions.keys()]
        side = "BOT" if order.side == "buy" else "SLD"
        sign = 1 if side == "BOT" else -1
        if any((fill.order_key, symbol, action, native) != (order.order_key, order.symbol, side, identity)
               or sign * (fill.notional_usd - fill.quantity * order.limit_price) > 0
               for fill, symbol, action, _, _, native in added):
            return False
        qty = sum(row[0].quantity for row in added)
        other = positions.keys() | after.keys()
        if any(positions.get(s) != after.get(s) for s in other - {order.symbol}):
            return False
        delta = after.get(order.symbol, (0,))[0] - positions.get(order.symbol, (0,))[0]
        if delta != sign * qty:
            return False
        if not remaining:
            return qty == order.quantity
        if remaining.keys() != working.keys():
            return False
        rest, total, _ = remaining[order.order_key]
        return total == filled + qty and rest == replace(order, quantity=order.quantity - qty, notional_bound=rest.notional_bound)

    def _open(self, trades):
        for trade in trades:
            self.active.update((_identity(trade.order), _identity(trade.orderStatus)))
            self.active_orders.add(_identity(trade.order))
        return trades

    def reqAllOpenOrders(self):
        trades = self._open(self.ib.reqAllOpenOrders())
        self.open_trades = tuple(trades)
        return trades

    def openTrades(self):
        return self._open(self.ib.openTrades())

    def reqExecutions(self, request):
        rows = self.ib.reqExecutions(request)
        for row in rows:
            ex = row.execution
            self.executions.add((ex.execId, _identity(ex), row.contract.symbol, ex.side))
        return rows


def _judge_terminal(
    book: _OrderBook, facts: PilotRiskFacts, attempt_id: str, item: PilotOrderReservation, attempt: dict,
) -> _Settlement:
    identity = _verified_identity(book, facts, attempt_id, item, attempt)
    if identity is None:
        return _CONFLICT
    ack = attempt["observation"]
    fills = [f for f in facts.fills if f.order_key == item.order.order_key]
    filled = sum((f.quantity for f in fills), Decimal(0))
    gross = sum((f.notional_usd for f in fills), Decimal(0))
    if (filled != exact_decimal(ack["filled_quantity"], "filled")
            or not _terminal_amount_matches(book, attempt, filled, gross)):
        return _CONFLICT
    proof = PilotUnknownResolution(
        facts.exposure.account_id, attempt_id, ack["broker_order_id"], ack["status"], filled, gross, attempt_id,
    )
    if _session_conflict(book, identity, item.order, proof, *_session_evidence(book.ib, identity)):
        return _CONFLICT
    if "pilot_resolution" in attempt and proof.status == "Filled":
        full = _full_fill(facts, attempt_id, item, identity, filled, gross)
        return _completed_verdict(book, facts, item, identity, fallback=full, saved_proof=proof)
    if attempt["certainty"] == "UNKNOWN" or "pilot_resolution" in attempt:
        return _completed_verdict(book, facts, item, identity, saved_proof=proof)
    result = _completed_verdict(book, facts, item, identity, fallback=_Settlement(_Verdict.VERIFIED, proof))
    # The journal is already terminal. A matching proof permits reconciliation, never a second resolution.
    return _Settlement(result.verdict)


def _proof_backed(facts: PilotRiskFacts, item: PilotOrderReservation, proof: PilotUnknownResolution | None) -> bool:
    fills = [f for f in facts.fills if f.order_key == item.order.order_key]
    return proof is not None and proof.filled_quantity == sum((f.quantity for f in fills), Decimal(0)) and (
        proof.filled_notional_usd == sum((f.notional_usd for f in fills), Decimal(0)))


def _unknown_resolution(
    book: _OrderBook, facts: PilotRiskFacts, attempt_id: str, item: PilotOrderReservation, attempt: dict,
) -> PilotUnknownResolution | None:
    expected = _verified_identity(book, facts, attempt_id, item, attempt)
    if expected is None:
        return None
    # A local Trade can still hold the reference we sent. Require the broker
    # to echo it on a unique completed order, including after a timeout.
    terminal = _completed_verdict(book, facts, item, expected)
    if terminal.verdict is not _Verdict.VERIFIED:
        return None
    # The same proof-versus-executions check as a still-known order: a claim the account's fills cannot back is no proof.
    return terminal.resolution if _proof_backed(facts, item, terminal.resolution) else None


def _broker_id_of(attempt: dict):
    observation = attempt.get("observation")
    return observation and observation["broker_order_id"]


def _foreign_broker_mapping(keys: OrderKeys, key, broker_id, mapped_unknown: bool) -> bool:
    # A missing receipt ID does not invalidate the trusted mapping
    # for provisional fills. It cannot by itself settle the order.
    return bool((broker_id or not mapped_unknown) and any(
        mapped == key and f"{client}:{number}" != broker_id for (_, client, number), mapped in keys.items()
    ))


@dataclass
class _Scan:
    state: Any
    bound: dict
    attempts: dict
    facts: PilotRiskFacts
    outcomes: dict = field(default_factory=dict)
    proofs: dict = field(default_factory=dict)
    advances: list = field(default_factory=list)
    waiting: set = field(default_factory=set)


def _classify(scan: _Scan, owners: _WorkingAttempts, book: _OrderBook, attempt_id: str, item) -> None:
    attempt = scan.attempts.get(attempt_id, {})
    certainty = attempt.get("certainty")
    broker_id = _broker_id_of(attempt)
    if broker_id and attempt["observation"]["status"] in _TERMINAL_STATUSES:
        settlement = _judge_terminal(book, scan.facts, attempt_id, item, attempt)
    elif certainty == "UNKNOWN":
        try:
            proof = _unknown_resolution(book, scan.facts, attempt_id, item, attempt)
        except Exception:
            # Keep observing provisional fills and losses until the broker can prove the outcome.
            proof = None
        settlement = _Settlement(_Verdict.VERIFIED, proof) if proof else _WAIT
    elif certainty == "KNOWN_PENDING":
        settlement = _judge_working(book, scan.facts, attempt_id, item, attempt, scan.state.fills)
    else:
        settlement = _NOOP
    if settlement.verdict is _Verdict.CONFLICT:
        raise _SettlementConflict(_REVIEW)
    if settlement.verdict is _Verdict.INSUFFICIENT:
        scan.waiting.add(attempt_id)
    elif settlement.resolution is not None:
        scan.proofs[attempt_id] = settlement.resolution
    else:
        scan.outcomes[attempt_id] = PilotOrderEvidence(attempt_id, broker_id, item.order.order_key)
        if settlement.advance:
            scan.advances.append((item, attempt, owners.get(attempt_id)))


def _scan_pending(guard: PilotReservationGuard, facts: PilotRiskFacts, owners: _WorkingAttempts, book: _OrderBook):
    """Judge every bound reservation first; on any failure still let QPK observe the loss facts."""
    try:
        state = guard.read_state()
        if len(state.pending) > 1:
            # Stage A runs one working order at a time. More is an anomaly: nothing is settled, a human decides.
            raise _SettlementConflict(_REVIEW)
        bound = {p.attempt_id: p for p in state.pending if p.attempt_id is not None}
        attempts = guard.session.read_state()["attempts"] if bound else {}
        for attempt_id, item in bound.items():
            attempt = attempts.get(attempt_id, {})
            if _foreign_broker_mapping(book.keys, item.order.order_key, _broker_id_of(attempt),
                                       attempt.get("certainty") == "UNKNOWN" or "pilot_resolution" in attempt):
                if attempt.get("certainty") == "KNOWN_PENDING":
                    raise _SettlementConflict(_REVIEW)
                facts = replace(facts, exposure=replace(facts.exposure, reconciled=False))
        scan = _Scan(state, bound, attempts, facts)
        for attempt_id, item in bound.items():
            _classify(scan, owners, book, attempt_id, item)
    except Exception as exc:
        # Preserve QPK's loss observations even when the journal is unavailable.
        observation = guard.observe_pilot_risk(facts=facts)
        if isinstance(exc, _SettlementConflict):
            guard.record_observation_gap()
        raise PilotCapRejected(*observation.reasons or (_REVIEW,)) from exc
    return scan
