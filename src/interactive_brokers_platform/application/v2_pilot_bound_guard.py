"""Pilot reservation guard that keeps the dispatch grant and the exact working-order totals."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime

from quant_platform_kit.common.execution_state import AccountSubmissionGrant
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard, PilotRiskFacts
from quant_platform_kit.risk.pilot_live_cap import exact_decimal

from .v2_pilot_facts import PilotBaseline
from .v2_pilot_live_outcomes import _WorkingAttempts
from .v2_pilot_run_lease import PilotSession
from .v2_pilot_trade_evidence import TradeEvidence


@dataclass(frozen=True, kw_only=True)
class FlexCloseFacts(PilotRiskFacts):
    """Freshly read historical statement with a distinct end of coverage."""

    opening: PilotBaseline
    covered_until: datetime


class _BoundGuard(PilotReservationGuard):
    """Retain the grant for the second binding check inside this synchronous dispatch."""
    session: PilotSession
    grant: AccountSubmissionGrant
    reservation_id: str
    working: _WorkingAttempts
    trade: TradeEvidence
    admitting = False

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

    def _merge(self, state, facts, fills, journal, reconciliation, amounts, bound_attempt):
        if isinstance(facts, FlexCloseFacts):
            # Fresh Flex reads cover historical sessions only through their close.
            state = replace(state, watermark=facts.covered_until)
        # QPK reconstructs gross from a float average. Supply the original
        # decimal total for those observations that cannot round-trip exactly.
        for item in state.pending:
            owner = self.working.get(item.attempt_id)
            key = item.order.order_key
            if owner and owner.derived_total and key in amounts:
                attempt = journal["attempts"][item.attempt_id]
                amounts[key] = owner.gross(
                    exact_decimal(attempt["filled_quantity"], "filled"),
                    exact_decimal(attempt["observation"]["average_fill_price"], "price"),
                )
        return super()._merge(state, facts, fills, journal, reconciliation, amounts, bound_attempt)

    def bind_submission(self, *, reservation_id: str, grant: AccountSubmissionGrant) -> None:
        self.trade.decision.attempt_id = grant.attempt_id
        super().bind_submission(reservation_id=reservation_id, grant=grant)
        self.grant, self.reservation_id = grant, reservation_id
