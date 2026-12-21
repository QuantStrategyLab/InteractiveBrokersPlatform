"""Numbered account smoke claims and their exact journal proofs."""

from dataclasses import replace
from datetime import date, datetime

from quant_platform_kit.common._pilot_observation_marker import not_submitted
from quant_platform_kit.common.models import OrderIntent
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardRejected

from .v2_pilot_children import complete_fill, matching_attempt
from .v2_pilot_run_lease import PilotSession
from .v2_pilot_storage import claim_opportunity

SMOKE_REVIEW = "PILOT_SMOKE_REVIEW"
MAX_SMOKE_ATTEMPTS = 100
_SCHEMA = "pilot-smoke-claim.v1"


def smoke_key(root: str, seq: int) -> str:
    return root if seq == 1 else f"{root}/{seq}"


def _proof(session, attempts, claim, seq):
    if claim["schema_version"] != _SCHEMA or claim["side"] != "buy" or claim["quantity"] != 1:
        raise SessionGuardRejected(SMOKE_REVIEW)
    order = OrderIntent(claim["symbol"], "buy", 1, "limit", claim["limit_price"], "DAY",
                        session.account_id, {"pilot_smoke": True, "pilot_smoke_seq": seq})
    digest = session._order(order)[0]
    match = matching_attempt(session, attempts, claim["intent_id"], digest, 1)
    if not match:
        raise SessionGuardRejected(SMOKE_REVIEW)
    aid, attempt = match
    if complete_fill(session, aid, attempt, claim["intent_id"], digest, 1):
        return True
    if not not_submitted(attempt):
        raise SessionGuardRejected(SMOKE_REVIEW)
    return False


def smoke_pending(session: PilotSession) -> int | None:
    """Return the first unused number only if every earlier attempt was never sent."""
    store = replace(session.store, namespace="smoke")
    try:
        attempts = session.read_state()["attempts"]
        for seq in range(1, MAX_SMOKE_ATTEMPTS + 1):
            marker = store.read_marker(smoke_key(session.account_root, seq))
            if marker is None:
                # No unexplained history is allowed before the first proven smoke fill.
                if len(attempts) == seq - 1:
                    return seq
                break
            if _proof(session, attempts, marker["metadata"], seq):
                return None
    except Exception as exc:
        raise SessionGuardRejected(SMOKE_REVIEW) from exc
    raise SessionGuardRejected(SMOKE_REVIEW)


def claim_smoke(
    session: PilotSession, order: OrderIntent, signal_date: date, trade_date: date, now: datetime,
) -> dict[str, object]:
    metadata: dict[str, object] = dict(
        schema_version=_SCHEMA, signal_date=signal_date.isoformat(), trade_date=trade_date.isoformat(),
        symbol=order.symbol, side=order.side, quantity=order.quantity, limit_price=order.limit_price,
        intent_id=session.intent_id, created_at=now.isoformat(),
    )
    store = replace(session.store, namespace="smoke")
    try:
        key = smoke_key(session.account_root, order.metadata["pilot_smoke_seq"])
        created = claim_opportunity(store, key, metadata)
    except Exception as exc:
        raise SessionGuardRejected(SMOKE_REVIEW) from exc
    if not created:
        raise SessionGuardRejected(SMOKE_REVIEW)
    return metadata
