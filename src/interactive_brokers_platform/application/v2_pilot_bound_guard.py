"""Pilot reservation guard that keeps the dispatch grant and the exact working-order totals."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal

from quant_platform_kit.common.execution_state import AccountSubmissionGrant
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard, PilotRiskFacts
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardRejected
from quant_platform_kit.risk.pilot_live_cap import exact_decimal

from .order_settlement import SettlementStore
from .v2_pilot_facts import PilotBaseline
from .v2_pilot_live_outcomes import _REVIEW
from .v2_pilot_market import _seconds
from .v2_pilot_order_evidence import _fill_average
from .v2_pilot_run_lease import PilotSession
from .v2_pilot_trade_evidence import TradeEvidence


@dataclass(frozen=True, kw_only=True)
class FlexCloseFacts(PilotRiskFacts):
    """Freshly read historical statement with a distinct end of coverage."""

    opening: PilotBaseline
    covered_until: datetime


def _verified_gross(executions, quantity: Decimal, average: float) -> Decimal:
    if sum(f.quantity for f in executions) != quantity:
        raise PilotCapRejected(_REVIEW)
    gross = sum((f.notional_usd for f in executions), Decimal(0))
    if _fill_average(gross, quantity) != average:
        raise PilotCapRejected(_REVIEW)
    return gross


class _BoundGuard(PilotReservationGuard):
    """Retain the grant for the second binding check inside this synchronous dispatch."""
    session: PilotSession
    grant: AccountSubmissionGrant
    reservation_id: str
    trade: TradeEvidence
    settlement: SettlementStore
    admitting = False
    claim_opportunity: Callable[[], None]

    def reserve_order(self, order, *, facts):
        oldest = min(quote.as_of for quote in facts.exposure.quotes.values())
        if _seconds(self._now() - oldest) > self._limits.max_quote_age_seconds - 5:
            raise PilotCapRejected("PILOT_QUOTE_TIME")
        reservation = super().reserve_order(order, facts=facts)
        self.reserved_bound = reservation.order.notional_bound
        # A marker failure leaves an unbound reservation for normal orphan recovery.
        try:
            self.claim_opportunity()
        except SessionGuardRejected as exc:
            raise PilotCapRejected(exc.reason) from exc
        except Exception as exc:
            raise PilotCapRejected("PILOT_EXECUTION_CLAIM_DENIED") from exc
        return reservation

    def read_state(self):
        self.trade.pending_checked = True
        self.trade.unresolved = None
        state = super().read_state()
        self.trade.unresolved = len(state.pending)
        return state

    def _save(self, state, version, *, confirm: bool = False) -> bool:
        # Observation-only CAS checks the lease in QPK but also needs M6 ownership.
        self.session.require_writer_authority()
        self.trade.unresolved = None
        candidate = self.admitting and state.pending and self.trade.decision.reservation_id is None
        if candidate:
            self.trade.reserved = None
        saved = super()._save(state, version, confirm=confirm)
        if saved:
            self.trade.unresolved = len(state.pending)
        if candidate:
            self.trade.reserved = int(saved)
            if saved:
                self.trade.decision.reservation_id = state.pending[-1].reservation_id
        return saved

    def _commit(self, facts, **kwargs):
        if isinstance(facts, FlexCloseFacts):
            return super()._commit(facts, **kwargs)
        self.trade.observation_pending = True
        result = super()._commit(facts, **kwargs)
        self.trade.observation_pending = False
        return result

    def _missed(self, *args, **kwargs) -> None:
        # QPK returns only after a confirmed stop CAS or journal append. A
        # failed fallback must survive any later cleanup in this same call.
        prior = self.trade.hold_lease
        self.trade.hold_lease = True
        super()._missed(*args, **kwargs)
        self.trade.hold_lease = prior
        self.trade.observation_pending = False

    def _evaluate_loss(self, facts, now, state=None, *, initializing=False):
        if isinstance(facts, FlexCloseFacts):
            # recover prepares the next opening before evaluating loss. Price
            # the close against the opening of the session that just ended.
            b = facts.opening
            facts = replace(facts, exposure=replace(facts.exposure, trade_date=b.trade_date),
                            loss=replace(facts.loss, first_day=b.trade_date == b.pilot_start,
                                         day_start_nav_usd=b.day_start_nav_usd))
        return super()._evaluate_loss(facts, now, state, initializing=initializing)

    def _journal_amounts(self, state, journal):
        # QPK also uses these amounts for disputed turnover before it reaches _merge.
        amounts = super()._journal_amounts(state, journal)
        for item in state.pending:
            key = item.order.order_key
            if key not in amounts:
                continue
            attempt = journal["attempts"][item.attempt_id]
            if "pilot_resolution" in attempt:
                continue
            ack = self.settlement._read(item.attempt_id, "pilot_ack")
            if ack and "executions" in ack:
                # Until reconciliation only the acknowledged subtotal is proven.
                amounts[key] = Decimal(ack["filled_notional_usd"])
        return amounts

    def _merge(self, state, facts, fills, journal, reconciliation, amounts, bound_attempt):
        if isinstance(facts, FlexCloseFacts):
            # Fresh Flex reads cover historical sessions only through their close.
            state = replace(state, watermark=facts.covered_until)
        # The ACK and prior cap fills have been checked by execution ID. QPK persists these
        # exact fills with the observation. Only the average crosses the float boundary.
        for item in state.pending:
            key = item.order.order_key
            if key not in amounts or not reconciliation:
                continue
            attempt = journal["attempts"][item.attempt_id]
            if "pilot_resolution" in attempt:
                continue
            quantity = exact_decimal(attempt["filled_quantity"], "filled")
            executions = [f for f in fills.values() if f.order_key == key]
            gross = _verified_gross(executions, quantity, attempt["observation"]["average_fill_price"])
            if amounts[key] != gross:
                # Legacy receipts must still reproduce QPK's journal amount exactly.
                ack = self.settlement._read(item.attempt_id, "pilot_ack")
                if not ack or "executions" not in ack or Decimal(ack["filled_quantity"]) >= quantity:
                    raise PilotCapRejected(_REVIEW)
                amounts[key] = gross
        return super()._merge(state, facts, fills, journal, reconciliation, amounts, bound_attempt)

    def bind_submission(self, *, reservation_id: str, grant: AccountSubmissionGrant) -> None:
        self.trade.decision.attempt_id = grant.attempt_id
        super().bind_submission(reservation_id=reservation_id, grant=grant)
        self.grant, self.reservation_id = grant, reservation_id
