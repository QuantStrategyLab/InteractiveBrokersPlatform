"""Read-only V2 decisions for an observed pilot account."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from functools import cached_property

from quant_platform_kit.risk import V2PolicySpec, load_v2_policy
from quant_platform_kit.risk.capital_scaling import CapitalScalingDecision
from quant_platform_kit.risk.pilot_execution_limits import PilotExecutionLimits, PilotLimitError

from .v2_paper_service import build_v2_simplified_target_weights, compute_whole_share_deviation_pp
from .v2_pilot_children import ChildLookup
from .v2_pilot_facts import PilotSnapshot, _ET
from .v2_pilot_plan import V2Weights, build_pilot_planner, build_scaling_reader, scaling_decision, signal_prices
from .v2_pilot_runtime import PilotPlan
from .v2_pilot_signal_inputs import signal_date_for
from .v2_pilot_signal_state import SignalError, SignalState, load_signal, portfolio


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
    full[cash] = full.get(cash, 0.0) + (1.0 - fraction)
    full = {s: w for s, w in sorted(full.items()) if w > 0.0}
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
    if checkpoint.signal_date.month == checkpoint.state.trade_date.month:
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

    def bind(self) -> PilotSignals:
        """One lease, one checkpoint and one verified portfolio across all three plans."""
        return replace(self, _bound=_Checkpoint(self._read()))

    def _read(self) -> SignalState:
        if self._bound is not None:
            return self._bound.state
        try:
            state, _ = load_signal(self.uri, self.registration_sha256, self.risk_tier)
            if state.trade_date != self.now().astimezone(_ET).date():
                raise ValueError
            return state
        except Exception:
            raise PilotLimitError("PILOT_SIGNAL_STATE_UNAVAILABLE") from None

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

    def plan(
        self, signal_date: date, snapshot: PilotSnapshot, limits: PilotExecutionLimits,
        scaling: CapitalScalingDecision, lookup: ChildLookup | None = None,
    ) -> PilotPlan:
        if self.table != limits.substitution_table or self.risk_tier != limits.risk_tier:
            raise PilotLimitError("PILOT_APPROVAL_INVALID")
        return build_pilot_planner(self.read_weights)(signal_date, snapshot, limits, scaling, lookup)
