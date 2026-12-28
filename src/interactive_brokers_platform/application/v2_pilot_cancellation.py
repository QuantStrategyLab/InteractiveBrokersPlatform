"""Cancel one working order of the pilot cycle: end of day, a stop, or a new quote."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from quant_platform_kit.common._pilot_loss_lock import blocking
from quant_platform_kit.common._pilot_schedule import sleeve

from .v2_pilot_children import CANCEL_OUTCOME, CANCEL_REQUEST, ordinary_child
from .v2_pilot_live_orders import check_cancel_stops, final_cancel
from .v2_pilot_live_outcomes import _REVIEW, _identity
from .v2_pilot_rehearsal import PilotCycleResult
from .v2_pilot_runtime import _require
from .v2_pilot_settlement import _lock_reasons
from .v2_pilot_smoke import working_smoke

_WORKING = ("Submitted", "PreSubmitted", "Partial", "PartiallyFilled")


class _Cancellation:
    """Part of the pilot cycle, which supplies the runtime, the market and the stores."""

    _evidence: Any
    _marker_prefix: Any
    book: Any
    config: Any
    day: Any
    fuse: Any
    limits: Any
    market: Any
    r: Any
    risk: Any
    settlement: Any
    store: Any
    trade: Any

    def _cancel_open(self, signal_date: date) -> PilotCycleResult | None:
        state = self.risk.read_state()
        if len(state.pending) != 1 or blocking(_lock_reasons(state), True):
            return None
        [item] = state.pending
        aid, order = item.attempt_id, item.order
        if aid is None or order.trade_date != self.day:
            return None
        request = self.settlement._read(aid, CANCEL_REQUEST)
        if request is not None:
            if self.r.control_env is not None:
                outcome = self.settlement._read(aid, CANCEL_OUTCOME)
                if outcome and outcome.get("outcome") == "not_sent":
                    return self.trade.blocked((_REVIEW,))
            return self._cancel_pending(request)
        if not self._cancel_now(order, state):
            ack = self.settlement._read(aid, "pilot_ack")
            if not ack or not ack.get("acknowledged_at"):
                return None
            if self.r.now() - datetime.fromisoformat(ack["acknowledged_at"]) <= timedelta(seconds=300):
                return None
        key = f"{self._marker_prefix(signal_date)}/{order.symbol}"
        if not (ordinary_child(self.risk.session, key, item) or working_smoke(self.risk.session, key, item, state.history)):
            return None
        return self._cancel_working(item, key)

    def _cancel_now(self, order, state):
        if self.market.placement_closed(self.r.now()):
            return True
        if order.side == "buy" and order.symbol == "DBMF" and sleeve(state).get("trend_ended"):
            return True
        return bool(state.history and order.side == "buy" and (
            state.daily_latched_at or state.max_loss_latched_at or self.fuse.reductions_only
            or self.r.now() >= self.limits.cap_record.valid_until))

    def _cancel_working(self, item, key: str) -> PilotCycleResult | None:
        aid, order = item.attempt_id, item.order
        for trade in self.book.open_trades:
            perm, client, number, ref = _identity(trade.order)
            if (trade.order.account == self.config.account_id and client == self.r.ib.client.clientId
                    and ref == aid and self.book.keys.get((perm, client, number)) == order.order_key
                    and trade.orderStatus.status in _WORKING and trade.orderStatus.remaining > 0):
                return self._request_cancel(trade.order, aid, order.symbol, key)
        return None

    def _check_cancel_stops(self) -> None:
        check_cancel_stops(self)

    def _cancel_pending(self, request) -> PilotCycleResult:
        alerts = () if request.get("end_of_day") else ("PILOT_REQUOTE_PENDING",)
        return PilotCycleResult("completed", (), self._evidence(alerts))

    def _request_cancel(self, order, aid: str, symbol: str, key: str) -> PilotCycleResult:
        request: dict[str, object] = {"symbol": symbol, "trade_date": self.day.isoformat()}
        if (not self.market.placement_closed(self.r.now())
                and sum(row[CANCEL_REQUEST] == request for row in self.settlement.records()) >= 3):
            self.risk.session.require_writer_authority()
            self.store.claim_marker(f"{key}/requote-limit")
            reasons = ("PILOT_REQUOTE_LIMIT",)
            return PilotCycleResult("blocked", reasons, self._evidence(reasons))
        self._check_cancel_stops()
        now, close = self.r.now(), self.market.market_close
        assert close is not None
        _require(now < close, "FUSE_SESSION_BLOCKED")
        if self.market.placement_closed(now):
            request["end_of_day"] = True
        if self.settlement._create(aid, CANCEL_REQUEST, request) is True:
            final_cancel(self, aid, close)
            self.cancel_attempted = True
            self.trade.cancel_calls += 1
            if self.r.ib.cancelOrder(order) is None:
                return PilotCycleResult("unknown", (_REVIEW,), self.trade.evidence((_REVIEW,), interrupted=True))
            if self.r.control_env is not None:
                self.settlement._create(aid, CANCEL_OUTCOME, {"outcome": "sent"})
        return self._cancel_pending(request)
