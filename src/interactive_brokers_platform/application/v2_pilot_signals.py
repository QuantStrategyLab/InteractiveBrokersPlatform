"""Checkpoint-bound V2 decisions for an observed pilot account."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from functools import cached_property

from quant_platform_kit.common._pilot_schedule import sleeve
from quant_platform_kit.portfolio_book.weights import build_v2_simplified_target_weights, compute_whole_share_deviation_pp
from quant_platform_kit.risk import V2PolicySpec, load_v2_policy
from quant_platform_kit.risk.capital_scaling import CapitalScalingDecision
from quant_platform_kit.risk.pilot_execution_limits import PilotExecutionLimits, PilotLimitError

from .v2_pilot_bound_guard import _BoundGuard
from .v2_pilot_automatic import mandatory, monthly, select_book
from .v2_pilot_children import ChildLookup
from .v2_pilot_facts import PilotSnapshot, _ET
from .v2_pilot_plan import V2Weights, build_pilot_planner, build_scaling_reader, scaling_decision, signal_prices
from .v2_pilot_run_lease import track_writes
from .v2_pilot_runtime import PilotPlan
from .v2_pilot_signal_inputs import signal_date_for
from .v2_pilot_signal_state import SignalError, SignalState, load_signal, portfolio, save_signal


@dataclass(frozen=True)
class _Checkpoint:
    state: SignalState

    @cached_property
    def signal_date(self):
        return signal_date_for(self.state.trade_date)

    @cached_property
    def spec(self) -> V2PolicySpec:
        policy = load_v2_policy()
        policy.require_frozen()
        return policy

    @cached_property
    def target(self):
        return portfolio(self.state.trade_date, self.state.prior_regime_risk_on, self.spec)


def _weights(
    checkpoint: _Checkpoint, scaling: CapitalScalingDecision,
    snapshot: PilotSnapshot, table: Mapping[str, str],
) -> V2Weights:
    state, spec, target = checkpoint.state, checkpoint.spec, checkpoint.target
    regime = target.bucket_a.regime_risk_on
    if regime != state.regime_risk_on or target.target_weights != state.weights:
        return V2Weights({}, {}, False, ("PILOT_SIGNAL_CHANGED",))
    fraction = scaling.lambda_eff
    if fraction is None or scaling.state.hold:
        return V2Weights({}, {}, True, ())
    cash = spec.policy.cash_proxy
    full = {s: fraction * float(w) for s, w in target.target_weights.items()}
    full[cash] = full.get(cash, 0.0) + round(1.0 - fraction, 12)  # 1 - 0.9 is not 0.1
    full = {s: w for s, w in sorted(full.items()) if w > 0.0}
    if snapshot.sizing_nav is not None:
        return V2Weights(full, full, True, ())
    required = set(full) | {spec.policy.core_equity[0][0], spec.bucket_b_symbol, cash}
    prices, reasons = signal_prices(snapshot, table, required)
    if reasons:
        return V2Weights(full, {}, False, reasons)
    nav = float(snapshot.risk.exposure.nav_usd)
    try:
        deviation = compute_whole_share_deviation_pp(nav, full, prices)
    except ValueError:
        return V2Weights(full, {}, False, ("WHOLE_SHARE_DEVIATION_FAILED",))
    if deviation <= spec.spec["whole_share_representability"]["max_deviation_pct_points"]:
        return V2Weights(full, full, True, ())
    try:
        effective = build_v2_simplified_target_weights(spec=spec, regime_risk_on=regime, lambda_eff=fraction)
        compute_whole_share_deviation_pp(nav, effective, prices)
    except ValueError:
        return V2Weights(full, {}, False, ("WHOLE_SHARE_SIMPLIFIED_FALLBACK_FAILED",))
    return V2Weights(full, effective, True, (), used_simplified_fallback=True)


def checkpoint_weights(
    state: SignalState, snapshot: PilotSnapshot, scaling: CapitalScalingDecision, table: Mapping[str, str],
) -> V2Weights:
    return _checkpoint_weights(_Checkpoint(state), snapshot, scaling, table)


def _checkpoint_weights(checkpoint, snapshot, scaling, table) -> V2Weights:
    if checkpoint.state.initial_build is None and checkpoint.signal_date.month == checkpoint.state.trade_date.month:
        if snapshot.risk.exposure.working:
            return V2Weights({}, {}, False, ("working_orders_present",), rebalance=False)
        return V2Weights({}, {}, True, (), rebalance=False)
    return _weights(checkpoint, scaling, snapshot, table)


@dataclass(frozen=True, repr=False)
class PilotSignals:
    """Bind the two runtime ports to the same protected account and policy."""

    uri: str
    registration_sha256: str
    risk_tier: str
    table: Mapping[str, str]
    now: Callable[[], datetime]
    _bound: _Checkpoint | None = None
    trend_off: bool = False
    guard: _BoundGuard | None = None
    verified: tuple | None = None

    def bind(self, signal_date: date, guard: _BoundGuard) -> PilotSignals:
        """Pin the first execution session before any opportunity can be claimed."""
        limits = guard.active_limits(guard.read_state())
        self = replace(self, risk_tier=limits.risk_tier, guard=guard)
        state, version = self._load()
        if signal_date != signal_date_for(state.trade_date):
            raise PilotLimitError("INVALID_SIGNAL_DATE")
        if state.initial_build == "pending":
            # Month open already has an ordinary rebalance. Both paths expire on roll.
            build = state.trade_date.isoformat() if signal_date.month == state.trade_date.month else None
            state = replace(state, initial_build=build)
            track_writes()
            try:
                save_signal(self.uri, state, self.registration_sha256, version, guard)
            except Exception:
                raise PilotLimitError("PILOT_SIGNAL_STATE_UNAVAILABLE") from None
            track_writes(enabled=False)
        return replace(self, _bound=_Checkpoint(state))

    def _load(self) -> tuple[SignalState, int]:
        try:
            state, version = load_signal(self.uri, self.registration_sha256, self.risk_tier)
            if state.trade_date != self.now().astimezone(_ET).date():
                raise ValueError
            return state, version
        except Exception:
            raise PilotLimitError("PILOT_SIGNAL_STATE_UNAVAILABLE") from None

    def _read(self) -> SignalState:
        return self._bound.state if self._bound is not None else self._load()[0]

    def build_scaling_reader(self) -> Callable[[], CapitalScalingDecision]:
        return build_scaling_reader(lambda: self._read().scaling)

    def read_weights(
        self, signal_date: date, scaling: CapitalScalingDecision, snapshot: PilotSnapshot,
    ) -> V2Weights:
        day = snapshot.risk.exposure.trade_date
        try:
            checkpoint = self._bound or _Checkpoint(self._read())
            if day != self.now().astimezone(_ET).date() or signal_date != checkpoint.signal_date:
                return V2Weights({}, {}, False, ("INVALID_SIGNAL_DATE",))
            state = checkpoint.state
            if state.trade_date != day or scaling_decision(state.scaling) != scaling:
                return V2Weights({}, {}, False, ("OD12_DECISION_CHANGED",))
            return _checkpoint_weights(checkpoint, snapshot, scaling, self.table)
        except SignalError as exc:
            return V2Weights({}, {}, False, exc.reasons)
        except PilotLimitError as exc:
            return V2Weights({}, {}, False, (exc.code,))
        except (ValueError, TypeError, ArithmeticError):
            return V2Weights({}, {}, False, ("V2_SIGNAL_EVALUATION_FAILED",))

    def _book(self, state, proof, version):
        if self.verified:
            raise PilotLimitError("PILOT_SIGNAL_CHANGED")
        save_signal(self.uri, replace(state, book=proof), self.registration_sha256, version, self.guard)

    def _scheduled(self, day, snapshot, limits, scaling, lookup):
        risk, (current, version) = self.verified or (self.guard.read_state(), self._load())
        state = self._read()
        if self.guard.active_limits(risk) != limits or state.trade_date != risk.trade_date:
            raise PilotLimitError("PILOT_APPROVAL_INVALID")
        if state.funds and (state.funds["step"], state.funds["flow"]) != (risk.history["step"], risk.history["flow"]):
            raise PilotLimitError("PILOT_SIGNAL_CHANGED")
        if plan := mandatory(snapshot, limits, risk.history, lookup):
            return plan
        if not snapshot.sizing_nav or scaling.lambda_eff is None:
            return PilotPlan({}, {}, True, (), (), rebalance=False)
        inputs = self.read_weights(day, scaling, snapshot)
        if not inputs.is_valid or not inputs.rebalance:
            return PilotPlan({}, {}, inputs.is_valid, inputs.reason_codes, (), rebalance=inputs.rebalance)
        simple = build_v2_simplified_target_weights(spec=self._bound.spec, regime_risk_on=state.regime_risk_on,
                                                   lambda_eff=scaling.lambda_eff)
        off = self.trend_off or risk.history.get("trend_ended", False)
        if replace(current, book=state.book) != state:
            raise PilotLimitError("PILOT_SIGNAL_CHANGED")
        targets, eligible, proof = select_book(inputs.full_target_weights, simple, snapshot, limits, off, current.book)
        if current.book is None:
            self._book(current, proof, version)
        eligible = eligible and not any((risk.daily_latched_at, risk.max_loss_latched_at))
        return monthly(snapshot, limits, scaling, targets, eligible, lookup)

    def plan(
        self, signal_date: date, snapshot: PilotSnapshot, limits: PilotExecutionLimits,
        scaling: CapitalScalingDecision, lookup: ChildLookup | None = None,
    ) -> PilotPlan:
        if self.table != limits.substitution_table or self.risk_tier != limits.risk_tier:
            raise PilotLimitError("PILOT_APPROVAL_INVALID")
        if limits.books:
            return self._scheduled(signal_date, snapshot, limits, scaling, lookup)
        off = self.trend_off
        if limits.trend and self.guard:
            risk = self.verified[0] if self.verified else self.guard.read_state()
            off = off or sleeve(risk).get("trend_ended", False)
            if off and snapshot.risk.exposure.holdings.get("DBMF"):
                return mandatory(snapshot, limits, dict(ended=False, trend_ended=True), lookup)
        planner = build_pilot_planner(self.read_weights, trend_off=off)
        return planner(signal_date, snapshot, limits, scaling, lookup)
