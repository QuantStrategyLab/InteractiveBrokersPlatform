"""One create-only smoke claim per account and its journal proof."""

from dataclasses import replace
from datetime import date, datetime

from quant_platform_kit.common.models import OrderIntent
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardRejected

from .v2_pilot_run_lease import PilotSession

SMOKE_REVIEW = "PILOT_SMOKE_REVIEW"
_SCHEMA = "pilot-smoke-claim.v1"


def smoke_pending(session: PilotSession) -> bool:
    store = replace(session.store, namespace="smoke")
    try:
        if not store.has_marker(session.account_root):
            # A new account has no attempts; earlier order history without a smoke claim needs Owner review.
            if not session.read_state()["attempts"]:
                return True
            raise SessionGuardRejected(SMOKE_REVIEW)
        marker = store.read_marker(session.account_root)
        if marker is not None:
            claim = marker["metadata"]
            if claim["schema_version"] == _SCHEMA and claim["side"] == "buy" and claim["quantity"] == 1:
                for attempt in session.read_state()["attempts"].values():
                    if (attempt["intent_id"] == claim["intent_id"] and attempt["certainty"] == "TERMINAL"
                            and attempt["observation"]["status"] == "Filled"
                            and attempt["filled_quantity"] == attempt["quantity"] == 1):
                        return False
    except Exception as exc:
        raise SessionGuardRejected(SMOKE_REVIEW) from exc
    raise SessionGuardRejected(SMOKE_REVIEW)


def claim_smoke(
    session: PilotSession, order: OrderIntent, signal_date: date, trade_date: date, now: datetime,
) -> None:
    metadata = dict(
        schema_version=_SCHEMA, signal_date=signal_date.isoformat(), trade_date=trade_date.isoformat(),
        symbol=order.symbol, side=order.side, quantity=order.quantity, limit_price=order.limit_price,
        intent_id=session.intent_id, created_at=now.isoformat(),
    )
    store = replace(session.store, namespace="smoke")
    try:
        created = store.claim_marker(session.account_root, metadata=metadata)
    except Exception as exc:
        raise SessionGuardRejected(SMOKE_REVIEW) from exc
    if not created:
        raise SessionGuardRejected(SMOKE_REVIEW)
