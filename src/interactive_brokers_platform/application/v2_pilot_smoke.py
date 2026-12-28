"""Numbered account smoke claims and their exact journal proofs."""

from dataclasses import replace
from datetime import date, datetime
from itertools import count

from quant_platform_kit.common._pilot_observation_marker import not_submitted
from quant_platform_kit.common.models import OrderIntent
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardRejected

from .order_settlement import SettlementStore
from .v2_pilot_children import complete_fill, matching_attempt, sent_cancel
from .v2_pilot_run_lease import PilotSession
from .v2_pilot_storage import claim_opportunity

SMOKE_REVIEW = "PILOT_SMOKE_REVIEW"
MAX_SMOKE_ATTEMPTS = 100
_SCHEMA = "pilot-smoke-claim.v1"


def smoke_key(root: str, seq: int) -> str:
    return root if seq == 1 else f"{root}/{seq}"


def _digest(session, claim, seq):
    if (claim["schema_version"] != _SCHEMA or claim["side"] != "buy"
            or type(claim["quantity"]) is not int or claim["quantity"] != 1):
        raise SessionGuardRejected(SMOKE_REVIEW)
    order = OrderIntent(claim["symbol"], "buy", 1, "limit", claim["limit_price"], "DAY",
                        session.account_id, {"pilot_smoke": True, "pilot_smoke_seq": seq})
    return session._order(order)[0]


def _sequence(session, item, history, attempts):
    if not history:
        return len(attempts) if len(attempts) <= MAX_SMOKE_ATTEMPTS else None
    store = replace(session.store, namespace="smoke")
    for seq in count(1):
        marker = store.read_marker(smoke_key(session.account_root, seq))
        if not marker:
            return None
        if marker["metadata"]["intent_id"] == item.intent_id:
            return seq


def working_smoke(session: PilotSession, key: str, item, history=None) -> bool:
    """Before the first fill there is exactly one journal attempt per numbered smoke claim."""
    order = item.order
    if order.side != "buy" or order.quantity != 1:
        return False
    attempts = session.read_state()["attempts"]
    seq = _sequence(session, item, history, attempts)
    if not seq:
        return False
    daily = session.store.read_marker(smoke_key(f"{key}/smoke", seq))
    if daily is None:
        return False
    store = replace(session.store, namespace="smoke")
    account = store.read_marker(smoke_key(session.account_root, seq))
    if account is None:
        return False
    claim = account["metadata"]
    match = matching_attempt(session, attempts, item.intent_id, item.order_sha256, 1)
    return bool(match and match[0] == item.attempt_id and match[1]["certainty"] == "KNOWN_PENDING"
                and claim["trade_date"] == order.trade_date.isoformat() and claim["symbol"] == order.symbol
                and claim["intent_id"] == item.intent_id and _digest(session, claim, seq) == item.order_sha256
                and daily["metadata"] == {**claim, "pilot_smoke_seq": seq})


def _requested_cancel(session, aid, attempt, claim):
    if (attempt["certainty"] != "TERMINAL" or not attempt.get("pilot_resolution")
            or attempt["observation"]["status"] not in ("Cancelled", "ApiCancelled")
            or attempt["filled_quantity"] != 0):
        return False
    settlement = SettlementStore(session.store, account_id=session.account_id, profile=session.profile)
    request = sent_cancel(session, settlement, aid)
    expected = {"symbol": claim["symbol"], "trade_date": claim["trade_date"]}
    return request in (expected, {**expected, "end_of_day": True})


def _proof(session, attempts, claim, seq, day=None, closed=None):
    digest = _digest(session, claim, seq)
    match = matching_attempt(session, attempts, claim["intent_id"], digest, 1)
    if not match:
        # The prior verified close required an empty reservation book, a
        # terminal journal and full coverage of every system execution.
        if closed and day and claim["trade_date"] <= closed < day.isoformat():
            return None
        raise SessionGuardRejected(SMOKE_REVIEW)
    aid, attempt = match
    if complete_fill(session, aid, attempt, claim["intent_id"], digest, 1):
        return True
    if day is not None:
        if day <= date.fromisoformat(claim["trade_date"]):
            raise SessionGuardRejected(SMOKE_REVIEW)
        if attempt["certainty"] == "TERMINAL" and not attempt["filled_quantity"] and attempt.get("pilot_resolution"):
            return False
    if not (not_submitted(attempt) or _requested_cancel(session, aid, attempt, claim)):
        raise SessionGuardRejected(SMOKE_REVIEW)
    return False


def buy_smoke(guard, day, plan):
    if plan.orders and plan.orders[0].side == "buy":
        h = guard.read_state().history
        return smoke_pending(guard.session, day, h.get("sales", 0), h.get("previous_session"))
    return None


def smoke_pending(session: PilotSession, day: date | None = None, sales=0, closed=None) -> int | None:
    """Retry only after proven non-submission or a requested zero-fill cancellation."""
    store = replace(session.store, namespace="smoke")
    try:
        attempts = session.read_state()["attempts"]
        matched = 0
        for seq in count(1) if day else range(1, MAX_SMOKE_ATTEMPTS + 1):
            marker = store.read_marker(smoke_key(session.account_root, seq))
            if marker is None:
                # No unexplained history is allowed before the first proven smoke fill.
                if len(attempts) - sales == matched:
                    return seq
                break
            proof = _proof(session, attempts, marker["metadata"], seq, day, closed)
            matched += int(proof is not None)
            if proof:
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
