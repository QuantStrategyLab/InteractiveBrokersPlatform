"""The one place a pilot reservation can be released: verdicts first, then a fresh gate, then QPK."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Decimal

from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.risk.pilot_live_cap import MAX_LOSS_REACHED
from quant_platform_kit.common.pilot_reservations import (
    PilotOrderEvidence, PilotOrderReservation, PilotRecovery, PilotReservationGuard, PilotRiskFacts, PilotUnknownResolution,
    blocking, reducing_sell,
)

from .v2_pilot_children import complete_fill
from .v2_pilot_day_roll import _PROJECTED
from .v2_pilot_facts import OrderKeys
from .v2_pilot_live_outcomes import (
    _OPEN, _REVIEW, _apply_advance, _OrderBook, _scan_pending, _Scan, _WorkingAttempts,
)
from .v2_pilot_rehearsal import PilotReconciliation, PilotSettlement
from .v2_pilot_trade_evidence import TradeEvidence

_OBSERVE_ONLY = "PILOT_OBSERVATION_ONLY"


@dataclass(frozen=True)
class _Step:
    """The one QPK settlement call decided by the verdict stage: resolve, reconcile, recover or refused."""
    kind: str
    reservation_id: str | None = None
    outcome: PilotOrderEvidence | None = None
    resolution: PilotUnknownResolution | None = None
    # Recovery is built from the fresh state read just before the call, never from a stale watermark.
    recover_ids: tuple[str, ...] = ()


@dataclass
class _Plan:
    """The verdict of one cycle, from one broker snapshot. Nothing here has touched QPK."""
    facts: PilotRiskFacts
    step: _Step | None
    advances: list = field(default_factory=list)
    waiting: set = field(default_factory=set)
    bound: set = field(default_factory=set)


def _lock_reasons(state) -> tuple[str, ...]:
    """Every loss lock, stop, marker block or review in force, with QPK's own reason codes."""
    flags = (
        (MAX_LOSS_REACHED, state.max_loss_latched_at), ("PILOT_DAILY_LOSS_LATCHED", state.daily_latched_at),
        (_REVIEW, state.review_required), (state.loss_evidence_reason, state.loss_evidence_reason),
        ("PILOT_OBSERVATION_UNRECORDED", state.pending_observations or state.blocked_days),
    )
    return tuple(reason for reason, on in flags if on)


def _grant_gate(
    guard: PilotReservationGuard, *, released: bool, orders: str | None, order, facts: PilotRiskFacts,
) -> None:
    """Checked at the one place a grant is requested: no settle-only release, open order or lock.

    Only a sell that QPK classifies as reducing ignores the two loss locks; every other reason still refuses.
    """
    state = guard.read_state()
    if released or orders != "matched" or state.pending:
        raise PilotCapRejected(_OPEN if state.pending or orders == "open" else _REVIEW)
    if locks := blocking(_lock_reasons(state), reducing_sell(order, facts, state.pending)):
        raise PilotCapRejected(*locks)


def _locks(guard: PilotReservationGuard, plan: _Plan) -> tuple[str, ...]:
    """Fresh observation-only write plus a fresh state read: every lock, stop, block or review in force."""
    reasons = guard.hold_pilot_observation(facts=plan.facts).reasons
    state = guard.read_state()
    # An UNKNOWN attempt or a loss-evidence stop holds the account in review until QPK's own settlement clears
    # it (and refuses while the evidence is still bad). An observation gap is a real review.
    proving = ((plan.step is not None and plan.step.kind == "resolve")
               or state.loss_evidence_stopped_at is not None) and state.last_gap_at is None
    ignored = {_OBSERVE_ONLY, state.loss_evidence_reason, _REVIEW if proving else None}
    if plan.bound:
        ignored.update(_PROJECTED)
    found = (*reasons, *_lock_reasons(state))
    return tuple(dict.fromkeys(r for r in found if r not in ignored))


def _run(guard: PilotReservationGuard, facts: PilotRiskFacts, step: _Step) -> tuple[str, ...]:
    if step.kind == "resolve":
        return guard.observe_pilot_risk(facts=facts, resolution=step.resolution, strict=True).reasons
    if step.kind == "recover":
        state = guard.read_state()
        if tuple(p.reservation_id for p in state.pending) != step.recover_ids:
            raise PilotCapRejected(_REVIEW)
        return guard.recover(facts=facts, recovery=PilotRecovery(
            state.approval_id, state.trade_date, state.watermark, unsubmitted_reservation_ids=step.recover_ids,
        ), strict=True).reasons
    if step.reservation_id is None or step.outcome is None:
        raise PilotCapRejected(_REVIEW)
    guard.reconcile_submission(
        reservation_id=step.reservation_id, facts=facts, outcome=step.outcome, strict=True)
    return ()


def _settle_cycle(guard: PilotReservationGuard, plan: _Plan, owners: _WorkingAttempts) -> str | None:
    """The single release point. Return the sole reservation ID only after the pending set clears."""
    if plan.waiting:
        # Normal waiting is not a review stop; the observation keeps the gap closed.
        raise PilotCapRejected(*_locks(guard, plan), _REVIEW)
    step = plan.step
    # The loss observation is written before anything that can fail, so a failed journal write cannot hide a breach.
    # Settling an order that was already submitted adds no risk, so the two loss locks alone do not stop it
    # (QPK applies the same rule). Evidence, review, marker and every other reason still do.
    locks = blocking(_locks(guard, plan), True)
    if locks and step is not None:
        raise PilotCapRejected(*locks)
    try:
        for item, attempt, owner in plan.advances:
            _apply_advance(guard.session, item, plan.facts, attempt, owner)
    except Exception as exc:
        # The reservation stays; the breach above is already latched and the next cycle decides again.
        raise PilotCapRejected(_REVIEW) from exc
    if step is None:
        return None
    start = guard.read_state().pending
    facts = plan.facts
    if plan.bound:
        # Strict QPK settlement rechecks losses. Only actual losses apply to an existing order.
        loss = replace(facts.loss, pending_costs_usd=Decimal(0), new_costs_usd=Decimal(0))
        facts = replace(facts, loss=loss)
    reasons = _run(guard, facts, step)
    pending = guard.read_state().pending
    for attempt_id in plan.bound - {p.attempt_id for p in pending}:
        owners.pop(attempt_id, None)
    if reasons := blocking(reasons, True):
        raise PilotCapRejected(*reasons)
    return start[0].reservation_id if len(start) == 1 and not pending else None


def _bound_plan(scan: _Scan) -> _Plan:
    [attempt_id] = scan.bound
    if attempt_id in scan.unknown:
        step = _Step("resolve", resolution=scan.proofs[attempt_id]) if attempt_id in scan.proofs else None
    elif attempt_id in scan.outcomes:
        step = _Step("reconcile", scan.bound[attempt_id].reservation_id, outcome=scan.outcomes[attempt_id])
    else:
        step = None
    return _Plan(scan.facts, step, scan.advances, scan.waiting, set(scan.bound))


def _release_refused(guard: PilotReservationGuard, facts, reservation_id: str, outcome: PilotOrderEvidence) -> None:
    """A reservation whose order was never placed: same fresh-read lock check, then released."""
    _settle_cycle(guard, _Plan(facts, _Step("reconcile", reservation_id, outcome=outcome)), {})


def _recoverable(state, facts: PilotRiskFacts, keys: OrderKeys) -> bool:
    return bool(state.pending) and all(
        p.created_at < facts.account.observed_at and p.order.order_key not in keys.values() for p in state.pending
    ) and facts.exposure.reconciled and not facts.exposure.working and facts.loss.reconciled


def _unbound_cycle(guard: PilotReservationGuard, facts: PilotRiskFacts, keys: OrderKeys) -> PilotReconciliation:
    """No bound attempt: only an abandoned reservation (never bound to a grant) can remain."""
    state = guard.read_state()
    abandoned = bool(state.pending)
    if _recoverable(state, facts, keys):
        ids = tuple(p.reservation_id for p in state.pending)
        _settle_cycle(guard, _Plan(facts, _Step("recover", recover_ids=ids)), {})
    else:
        # The two loss locks alone do not end the cycle here: every order still meets _grant_gate, which refuses
        # all but a reducing sell. Any other reason (evidence, review, observation gap) still raises.
        if reasons := blocking(guard.observe_pilot_risk(facts=facts).reasons, True):
            raise PilotCapRejected(*reasons)
    if abandoned and guard.read_state().pending:
        return PilotReconciliation(orders="unresolved")
    # Abandoned reservations have no bound fill proof.
    return PilotReconciliation(orders="settled" if abandoned else "matched", fills="matched")


def _filled_intent(
    guard: PilotReservationGuard, item: PilotOrderReservation, released_id: str, facts: PilotRiskFacts,
) -> str | None:
    """Only the attempt bound before settlement can prove a complete fill."""
    if item.reservation_id != released_id or item.order.trade_date != facts.exposure.trade_date:
        return None
    session = guard.session
    attempt = session.read_state()["attempts"].get(item.attempt_id)
    if attempt and complete_fill(session, item.attempt_id, attempt, item.intent_id, item.order_sha256, item.order.quantity):
        return item.intent_id
    return None


def _reconcile_pilot_orders(
    guard: PilotReservationGuard, facts: PilotRiskFacts, owners: _WorkingAttempts, book: _OrderBook, trade: TradeEvidence,
) -> tuple[PilotReconciliation, str | None]:
    scan = _scan_pending(guard, facts, owners, book)
    if not scan.bound:
        return _unbound_cycle(guard, scan.facts, book.keys), None
    [item] = scan.bound.values()
    plan = _bound_plan(scan)
    if scan.advances and item.attempt_id not in owners:
        # A new connection cannot journal a partial fill. Observe losses and retain the entire reservation.
        if locks := blocking(_locks(guard, plan), True):
            raise PilotCapRejected(*locks, _REVIEW)
        return PilotReconciliation(orders="open", fills="unresolved"), None
    released_id = _settle_cycle(guard, plan, owners)
    result = PilotReconciliation(orders="matched", fills="matched")
    if released_id is not None:
        aid = item.attempt_id
        if proof := scan.proofs.get(aid):
            status, quantity = proof.status, proof.filled_quantity
        else:
            attempt = scan.attempts[aid]
            status, quantity = attempt["observation"]["status"], attempt["filled_quantity"]
        trade.settlements.append(PilotSettlement(aid, status, str(quantity)))
        return replace(result, orders="settled"), _filled_intent(guard, item, released_id, facts)
    return (replace(result, orders="open") if guard.read_state().pending else result), None
