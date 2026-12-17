"""Daily pilot child quantities and complete-fill proofs under the account lease."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal

from quant_platform_kit.common.execution_state import AccountSubmissionSession
from quant_platform_kit.common.models import OrderIntent
from quant_platform_kit.risk.pilot_live_cap import exact_decimal

MAX_CHILDREN = 20
CHILD_LIMIT = "PILOT_CHILD_LIMIT"


@dataclass(frozen=True)
class PilotChild:
    seq: int = 1
    # The first prepare freezes the full delta. Later children inherit only the unused shares.
    remaining: int | None = None

    def size(self, order: OrderIntent, delta: Decimal, ask: Decimal, cap: Decimal) -> int:
        price = exact_decimal(order.limit_price, "price")
        if order.side == "sell":
            price = max(price, ask)
        room = delta if self.remaining is None else self.remaining
        return int(min(delta, room, cap // price))


ChildLookup = Callable[[str, str, Mapping[str, Decimal]], PilotChild | None]


def complete_fill(session, attempt_id, attempt, intent_id, digest, quantity) -> bool:
    return (attempt["certainty"] == "TERMINAL" and attempt["attempt_id"] == attempt_id
            and attempt["owner_id"] == session.owner_id and attempt["profile"] == session.profile
            and attempt["intent_id"] == intent_id and attempt["order_sha256"] == digest
            and attempt["observation"]["status"] == "Filled"
            and attempt["filled_quantity"] == attempt["quantity"] == quantity)


def next_child(
    session: AccountSubmissionSession, key: str, symbol: str, side: str, intent_id: str,
    alerts: set[str],
) -> PilotChild | None:
    """Walk the create-only sequence. A missing proof ends this symbol, including old /1 claims."""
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
        quantity = metadata["quantity"]
        order = OrderIntent(symbol, side, quantity, "limit", metadata["limit_price"], "DAY",
                            session.account_id, {"pilot_child_seq": seq})
        digest = session._order(order)[0]
        if not any(complete_fill(session, aid, attempt, intent_id, digest, quantity)
                   for aid, attempt in attempts.items()):
            return None
        remaining -= quantity
    return None
