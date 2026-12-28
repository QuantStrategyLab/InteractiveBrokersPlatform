"""Daily pilot child quantities and terminal proofs under the account lease."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal

from quant_platform_kit.common._pilot_observation_marker import not_submitted
from quant_platform_kit.common.execution_state import AccountSubmissionSession
from quant_platform_kit.common.models import OrderIntent
from quant_platform_kit.risk.pilot_execution_limits import PilotQuote
from quant_platform_kit.risk.pilot_live_cap import exact_decimal

from .order_settlement import SettlementStore
from .v2_pilot_config import DELAYED
from .v2_pilot_pricing import limit_price

MAX_CHILDREN = 20
CANCEL_REQUEST = "pilot_cancel_requested"
CANCEL_OUTCOME = "pilot_cancel_outcome"
CHILD_LIMIT = "PILOT_CHILD_LIMIT"


@dataclass(frozen=True)
class PilotChild:
    seq: int = 1
    # The first prepare freezes the full delta. Later children inherit only the unused shares.
    remaining: int | None = None

    def size(self, order: OrderIntent, delta: Decimal, quote: PilotQuote, cap: Decimal) -> int:
        price = exact_decimal(order.limit_price, "price")
        if quote.source == DELAYED:
            price = limit_price(quote)
        elif order.side == "sell":
            price = max(price, limit_price(quote))
        room = delta if self.remaining is None else self.remaining
        return int(min(delta, room, cap // price))


ChildLookup = Callable[[str, str, Mapping[str, Decimal]], PilotChild | None]


def _matches(session, attempt_id, attempt, intent_id, digest, quantity) -> bool:
    return (attempt["attempt_id"] == attempt_id and attempt["quantity"] == quantity
            and attempt["owner_id"] == session.owner_id and attempt["profile"] == session.profile
            and attempt["intent_id"] == intent_id and attempt["order_sha256"] == digest)


def matching_attempt(session, attempts, intent_id, digest, quantity):
    matches = [(aid, attempt) for aid, attempt in attempts.items()
               if _matches(session, aid, attempt, intent_id, digest, quantity)]
    return matches[0] if len(matches) == 1 else None


def complete_fill(session, attempt_id, attempt, intent_id, digest, quantity) -> bool:
    return (_matches(session, attempt_id, attempt, intent_id, digest, quantity)
            and attempt["certainty"] == "TERMINAL" and attempt["observation"]["status"] == "Filled"
            and attempt["filled_quantity"] == quantity)


def _digest(session, symbol, side, seq, metadata):
    order = OrderIntent(symbol, side, metadata["quantity"], "limit", metadata["limit_price"], "DAY",
                        session.account_id, {"pilot_child_seq": seq})
    return session._order(order)[0]


def ordinary_child(session, key, item) -> bool:
    """Match the bound attempt to a numbered claim under today's symbol key."""
    attempt = session.read_state()["attempts"][item.attempt_id]
    order = item.order
    if attempt["certainty"] != "KNOWN_PENDING" or not _matches(
        session, item.attempt_id, attempt, item.intent_id, item.order_sha256, order.quantity,
    ):
        return False
    for seq in range(1, MAX_CHILDREN + 1):
        marker = session.store.read_marker(f"{key}/{seq}")
        if marker is None:
            break
        metadata = marker["metadata"]
        if seq == 1 and metadata.get("side") != order.side:
            break
        if _digest(session, order.symbol, order.side, seq, metadata) == item.order_sha256:
            return True
    return False


def sent_cancel(session, settlement, aid):
    """A LIVE claim alone cannot authorize another order after a stop or crash."""
    request = settlement._read(aid, CANCEL_REQUEST)
    if request is not None and session._deployment_identity.service_name != "pilot-paper":
        if settlement._read(aid, CANCEL_OUTCOME) != {"outcome": "sent"}:
            return None
    return request


def _child_fills(session, settlement, attempts, intent_id, digest, metadata) -> int | None:
    quantity = metadata["quantity"]
    claimed_intent = metadata.get("intent_id", intent_id)
    match = matching_attempt(session, attempts, claimed_intent, digest, quantity)
    if match and not_submitted(match[1]):
        return 0
    # Only a definite non-submission can cross an allocation change.
    if claimed_intent != intent_id:
        match = matching_attempt(session, attempts, intent_id, digest, quantity)
    if not match:
        return None
    aid, attempt = match
    if complete_fill(session, aid, attempt, intent_id, digest, quantity):
        return quantity
    if ("pilot_resolution" in attempt and attempt["certainty"] == "TERMINAL"
            and attempt["observation"]["status"] in ("Cancelled", "ApiCancelled")):
        request = sent_cancel(session, settlement, aid)
        if request is not None and not request.get("end_of_day"):
            return int(attempt["filled_quantity"])
    return None


def next_child(
    session: AccountSubmissionSession, key: str, symbol: str, side: str, intent_id: str,
    alerts: set[str], settlement: SettlementStore,
) -> PilotChild | None:
    """Walk the create-only sequence. A missing proof ends this symbol, including old /1 claims."""
    if session.store.has_marker(f"{key}/requote-limit"):
        return None
    first = session.store.read_marker(f"{key}/1")
    if first is None:
        return PilotChild()
    claim = first["metadata"]
    if claim.get("side") != side:
        return None
    remaining = claim["total"]
    attempts = session.read_state()["attempts"]
    for seq in range(1, MAX_CHILDREN + 1):
        marker = first if seq == 1 else session.store.read_marker(f"{key}/{seq}")
        if marker is None:
            return PilotChild(seq, remaining) if remaining > 0 else None
        if seq == MAX_CHILDREN:
            alerts.add(CHILD_LIMIT)
            return None
        metadata = marker["metadata"]
        digest = _digest(session, symbol, side, seq, metadata)
        filled = _child_fills(session, settlement, attempts, intent_id, digest, metadata)
        if filled is None:
            return None
        remaining -= filled
    return None
