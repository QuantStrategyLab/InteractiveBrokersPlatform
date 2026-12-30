"""Pilot reservation guard that keeps the dispatch grant and the exact working-order totals."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any
from uuid import uuid4
from decimal import Decimal, Inexact, localcontext

from quant_platform_kit.common import _pilot_schedule
from quant_platform_kit.common._pilot_loss_basis import _LossBasis
from quant_platform_kit.common.execution_state import AccountSubmissionGrant
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard, PilotRiskFacts
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardRejected
from quant_platform_kit.risk.pilot_live_cap import exact_decimal

from .order_settlement import SettlementStore
from .v2_pilot_live_outcomes import _REVIEW
from .v2_pilot_market import _seconds
from .v2_pilot_order_evidence import _fill_average
from .v2_pilot_run_lease import PilotSession
from .v2_pilot_trade_evidence import TradeEvidence


@dataclass(frozen=True, kw_only=True)
class FlexCloseFacts(PilotRiskFacts):
    """Freshly read historical statement with a distinct end of coverage."""

    covered_until: datetime
    interval: tuple | None = None


def _recognise(state, h, limits, old, value, day, stamp):
    basis = _LossBasis(old.day_start_nav_usd, state.first_day, None, None, None, value)
    return _pilot_schedule.observe(replace(state, history=h), limits, basis, day, stamp)


def _replay(state, limits, interval, now):
    old, candidate, *fresh = interval
    h = state.history.copy()
    later = []
    for sample in h.pop("disputed", []):
        day = date.fromisoformat(sample["day"])
        if day > old.trade_date:
            later.append(sample)
            continue
        sample = sample.copy()
        value = _confirmed_pnl(sample, limits, old, candidate)
        stamp = datetime.fromisoformat(sample["at"]) if "at" in sample else now
        if "certain" in sample:
            # Only the difference between the readings is open, not this loss.
            state = _recognise(state, h, limits, old, Decimal(sample.pop("certain")), day, stamp)
            h = state.history
        if value is None:
            if not fresh:
                raise PilotCapRejected(_REVIEW)
            age = sample.get("sessions", 0) + 1
            if age < 3:
                later.append(dict(sample, sessions=age))
                continue
            value = max(Decimal(sample["delta"]), fresh[0] - limits.initial_nav_usd - fresh[1])
        state = _recognise(state, h, limits, old, value, day, stamp)
        h = state.history
    if later:
        h["disputed"] = later
    return replace(state, history=h)


def _confirmed_pnl(sample, limits, old, candidate):
    if "delta" in sample:
        return None
    raw = sample["values"]
    pnl = (Decimal(raw["RealizedPnL"]) + old.realized_offset_usd
           + Decimal(raw["UnrealizedPnL"]) - old.initial_unrealized_usd)
    nav = Decimal(raw["NetLiquidation"])
    if not nav.is_finite():
        return pnl if pnl.is_finite() else candidate.day_start_nav_usd - limits.initial_nav_usd - candidate.flow
    delta = nav - limits.initial_nav_usd - old.flow
    rows = [Decimal(row[1]) for key, row in candidate.ledger["entries"].items()
            if key not in old.ledger["entries"] and key not in candidate.ledger.get("captured", [])]
    low, high = sum(min(v, 0) for v in rows), sum(max(v, 0) for v in rows)
    if not pnl.is_finite():
        movement = Decimal(raw["movement"]) if "movement" in raw else (
            Decimal(raw.get("TotalCashValue", "NaN")) - old.cash_usd)
        if movement.is_finite() and low <= movement <= high and movement:
            # Equity can show more of several movements than cash does.
            if movement != low and delta < movement:
                sample["delta"] = str(delta - movement)
                return None
            return delta - movement
        return delta - min(high, max(low, delta))
    tolerance = limits.pnl_tolerance_usd
    if not low - tolerance <= delta - pnl <= high + tolerance:
        sample["delta"] = str(min(delta, pnl))
        sample["certain"] = str(max(delta - low, pnl))
        return None
    return min(pnl, delta - min(high, max(low, delta - pnl)))


def _corroborated(raw, h, limits):
    values = raw.get("values", {})
    movement = Decimal(values.get("movement", "NaN"))
    result = Decimal(values.get("result", "NaN"))
    nav = Decimal(values.get("NetLiquidation", "NaN"))
    residual = nav - limits.initial_nav_usd - Decimal(h["flow"]) - movement - result
    if residual.is_finite() and abs(residual) <= limits.pnl_tolerance_usd:
        return movement
    return None


def _breach_limits(state, limits, day):
    """The daily limit and the floor that applied before today's first breach lowered them."""
    breach = state.history.get("breach", {}).get("day")
    floor = -limits.cap_record.max_loss if breach == day else Decimal(state.history["floor"])
    daily = state.max_daily_loss_usd
    if breach and breach < day:
        daily = min(daily, limits.lower_limits.max_daily_loss_usd)
    return daily, floor


def _unexplained(prior, sample):
    """A reading of another day, or one with a cash movement that the complete reading does not repeat."""
    movement = Decimal(prior["values"].get("movement", "NaN"))
    return (prior["day"] != sample["day"] or prior["at"] > sample["at"]
            or movement.is_finite() and movement and movement != Decimal(sample["values"].get("movement", "NaN")))


def _prior_loss(state, basis, old, new, tolerance):
    """Return the proven flow (or None), the flow to judge the loss with, and the loss basis of one reading."""
    nav, flow_before = Decimal(old["NetLiquidation"]), Decimal(state.history["flow"])
    # Use the completed book's P&L offsets. A transfer may have reached
    # NAV before cash, or occurred after the disputed reading.
    pnl = basis.pnl + sum(Decimal(old[k]) - Decimal(new[k]) for k in ("RealizedPnL", "UnrealizedPnL"))
    delta = nav - state.initial_nav_usd - flow_before
    flows = (basis.day_flow,)
    if Decimal(old.get("movement", "NaN")) != basis.day_flow:
        flows += (Decimal(old.get("confirmed", "0")),)
    flow = next((f for f in flows if pnl.is_finite() and abs(delta - f - pnl) <= tolerance), None)
    loss_flow = max(flows) if flow is None else flow
    return flow, loss_flow, replace(basis, day_flow=loss_flow, pilot_flow=flow_before + loss_flow, nav=nav, pnl=pnl)


def _prior_readings(state, facts, limits):
    """Yield only unresolved disputes (None) and corroborated losses, oldest first."""
    h = state.history
    sample = h["sample"]
    basis, errors = _LossBasis.from_facts(facts)
    tolerance = limits.pnl_tolerance_usd
    if errors or basis.conflicts(state.day_start_nav_usd, state.first_day, state.initial_nav_usd, tolerance):
        for prior in h.get("disputed", []):
            yield prior, None
        return
    # QPK lowers the floor on a first breach. Keep today's original threshold
    # when deciding which unresolved observations must survive that write.
    daily, floor = _breach_limits(state, limits, sample["day"])
    for prior in h.get("disputed", []):
        if _unexplained(prior, sample):
            yield prior, None
            continue
        if not Decimal(prior["values"]["NetLiquidation"]).is_finite():
            continue
        flow, loss_flow, loss = _prior_loss(state, basis, prior["values"], sample["values"], tolerance)
        if (state.day_start_nav_usd + loss_flow - loss.nav < daily
                and loss.nav - state.initial_nav_usd - loss.pilot_flow > floor):
            continue
        yield prior, None if flow is None else loss


def _confirm_movement(sample, h, limits):
    movement = _corroborated(sample, h, limits)
    if not movement:
        return
    prior = [p for p in h.get("disputed", []) if Decimal(p["values"].get("movement", "NaN")).is_finite()]
    if prior and all(p["day"] == sample["day"] and p["at"] < sample["at"]
                     and _corroborated(p, h, limits) == movement for p in prior):
        h["confirmed"] = str(movement)


def _revised(state, limits, old, candidate, now):
    previous = old.ledger.get("closes", {})
    records = candidate.ledger["closes"]
    if all(records[day] == row for day, row in previous.items()):
        return state
    # Rebuild the corrected return chain without granting a fresh budget,
    # clearing a breach or lowering a previously observed peak.
    original = state.history
    h = dict(original, index="1", peak="1", flow="0")
    # The history of the lower step starts at the breach, not before it.
    lower = {key: h.pop(key) for key in ("lower_peak", "lower_budget") if key in h}
    state = replace(state, history=h, day_start_nav_usd=state.initial_nav_usd)
    for day in sorted(previous):
        nav, flow = map(Decimal, records[day])
        basis = _LossBasis(state.day_start_nav_usd, False, None, flow, nav, None)
        if "breach" in original and day < original["breach"]["day"]:
            with localcontext() as ctx:
                ctx.traps[Inexact] = False
                _pilot_schedule._close(state.history, state, limits, basis)
        else:
            state.history.update(lower)
            lower = {}
            state = _pilot_schedule.observe(state, limits, basis, date.fromisoformat(day), now, close=True)
        state = replace(state, day_start_nav_usd=nav)
    state.history.update(lower)
    state.history["peak"] = str(max(Decimal(state.history["peak"]), Decimal(original["peak"])))
    return state


def _notices(h, values, limits):
    notices = dict(h.get("notices", {}))
    level = "lower_" if h["step"] == 2 else ""
    ratio = (1 - Decimal(h["index"]) / Decimal(h[level + "peak"])) / Decimal(h[level + "budget"])
    flags = dict(foreign="foreign" in values, outside="outside" in values,
                 excess=Decimal(values["NetLiquidation"]) > limits.cap_record.max_capital,
                 warning=3 * ratio >= 1, severe=3 * ratio >= 2)
    for name, on in flags.items():
        prior = notices.get(name, {"active": False, "count": 0})
        if on != prior["active"]:
            notices[name] = dict(active=on, count=prior["count"] + int(on))
    h["notices"] = notices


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

    def sync_trend(self, state, facts=None):
        updated = (_pilot_schedule.trend(state, facts, self._limits) if facts else
                   _pilot_schedule.save_sleeve(state, dict(_pilot_schedule.sleeve(state), trend_ended=True)))
        if updated == state:
            return False
        current, version = self._load()
        if current != state or not self._save(updated, version, confirm=True):
            raise PilotCapRejected(_REVIEW)
        return True

    def resume_sample(self):
        """Carry a fenced interrupted observation into mandatory replay. No grant or release."""
        state, version = self._load()
        marker, = state.pending_observations
        assert state.history is not None
        h = state.history.copy()
        sample = h.pop("sample", {})
        if sample.get("values"):
            if sample.get("operation") != marker.op_id:
                raise PilotCapRejected(_REVIEW)
            h["disputed"] = [*h.get("disputed", []), sample]
        if not self._save(replace(state, history=h, pending_observations=()), version, confirm=True):
            raise PilotCapRejected(_REVIEW)
        return self.read_state()

    def begin_sample(self, day, *, rolling=False):
        """Leave a durable stop if the writer disappears during the broker request."""
        if not self._limits.books:
            return None
        state, version = self._load()
        assert state.history is not None and self.session._run_lease is not None
        sample = dict(id=uuid4().hex, day=day.isoformat(), at=self._now().isoformat(), lease=self.session._run_lease.run_id,
                      journal=self.session.read_state()["generation"])
        history = state.history.copy()
        previous = history.get("sample")
        if previous and "values" in previous:
            history["disputed"] = [*history.get("disputed", []), previous]
        history["sample"] = sample
        if not self._save(replace(state, history=history), version):
            raise PilotCapRejected(_REVIEW)

        # The durable sample now fences a failed download, including an
        # empty response. A later writer can retry without stealing a lease.
        self.trade.hold_lease = self.trade.observation_pending = False

        def record(values):
            self.trade.hold_lease = True
            current, generation = self._load()
            assert current.history is not None
            if current.history.get("sample") != sample:
                raise PilotCapRejected(_REVIEW)
            raw: dict[str, Any] = dict(sample, values={tag: str(v) for tag, v in values.items()})
            if not rolling and "confirmed" in current.history:
                raw["values"]["confirmed"] = current.history["confirmed"]
            updated: dict[str, Any] = dict(current.history, sample=raw)
            _confirm_movement(raw, updated, self._limits)
            if not self._save(replace(current, history=updated), generation):
                raise PilotCapRejected(_REVIEW)
            self.trade.hold_lease = False
            if not rolling and updated.get("confirmed") and _corroborated(raw, updated, self._limits) == Decimal(updated["confirmed"]):
                return Decimal(updated["confirmed"])
        return record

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

    def _prepare_commit(self, state, facts, *args):
        # Replay before QPK records its first breach. Leave every dispute in
        # storage until the current observation's loss checks have been saved.
        sample = (state.history or {}).get("sample")
        if (sample and sample.get("operation") and not isinstance(facts, FlexCloseFacts)
                and state.history.get("disputed") and sample["day"] == state.trade_date.isoformat()):
            for prior, basis in _prior_readings(state, facts, self._limits):
                if basis:
                    at = datetime.fromisoformat(prior["at"])
                    state = _pilot_schedule.observe(state, self._limits, basis, state.trade_date, at)
                    losses = basis.measure(state.initial_nav_usd, state.day_start_nav_usd, state.first_day)
                    state = self._latch(state, self._accepted_breaches(state, losses), at, state.trade_date)
        return super()._prepare_commit(state, facts, *args)

    def _commit(self, facts, **kwargs):
        if isinstance(facts, FlexCloseFacts):
            return super()._commit(facts, **kwargs)
        self.trade.observation_pending = True
        result = super()._commit(facts, **kwargs)
        if result.state.history and result.state.history.get("sample"):
            self._finish_sample(facts)
        self.trade.observation_pending = False
        return result

    def _close_history(self, state, facts, recovery, now):
        if state.history and facts.interval:
            state = _revised(state, self._limits, facts.interval[0], facts.interval[1], now)
            state = _replay(state, self._limits, facts.interval, now)
            ledger = facts.interval[1].ledger
            h = dict(state.history, units=ledger.get("units", "1"), income=ledger.get("income", "0"))
            h.pop("confirmed", None)
            state = replace(state, history=h)
        return super()._close_history(state, facts, recovery, now)

    def _finish_sample(self, facts):
        state, version = self._load()
        assert state.history is not None
        h = state.history.copy()
        sample = h.pop("sample")
        if facts.loss.reconciled and facts.exposure.reconciled and sample.get("operation"):
            _notices(h, sample["values"], self.active_limits(state))
            h.pop("disputed", None)
            for prior, basis in _prior_readings(state, facts, self._limits):
                if basis is None:
                    h.setdefault("disputed", []).append(prior)
        else:
            h["disputed"] = [*h.get("disputed", []), sample]
        if not self._save(replace(state, history=h), version):
            raise PilotCapRejected(_REVIEW)

    def _missed(self, *args, **kwargs) -> None:
        # QPK returns only after a confirmed stop CAS or journal append. A
        # failed fallback must survive any later cleanup in this same call.
        prior = self.trade.hold_lease
        self.trade.hold_lease = True
        super()._missed(*args, **kwargs)
        self.trade.hold_lease = prior
        self.trade.observation_pending = False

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
