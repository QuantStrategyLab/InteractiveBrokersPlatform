"""Pilot reservation guard that keeps the dispatch grant and the exact working-order totals."""

from __future__ import annotations

from quant_platform_kit.common.execution_state import AccountSubmissionGrant
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard
from quant_platform_kit.risk.pilot_live_cap import exact_decimal

from .v2_pilot_live_outcomes import _WorkingAttempts
from .v2_pilot_run_lease import PilotSession


class _BoundGuard(PilotReservationGuard):
    """Retain the grant for the second binding check inside this synchronous dispatch."""
    session: PilotSession
    grant: AccountSubmissionGrant
    reservation_id: str
    working: _WorkingAttempts

    def _save(self, state, version, *, confirm: bool = False) -> bool:
        # Observation-only CAS checks the lease in QPK but also needs M6 ownership.
        self.session.require_writer_authority()
        return super()._save(state, version, confirm=confirm)

    def _merge(self, state, facts, fills, journal, reconciliation, amounts, bound_attempt):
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
        super().bind_submission(reservation_id=reservation_id, grant=grant)
        self.grant, self.reservation_id = grant, reservation_id
