"""PAPER observation inputs and in-memory day and signal projections."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
import time
from typing import Any

from quant_platform_kit.common import _pilot_schedule as schedule
from quant_platform_kit.common._pilot_loss_basis import _LossBasis
from quant_platform_kit.common.execution_state import submission_binding_digest
from quant_platform_kit.common.pilot_reservations import PilotRiskState, _execution_limits, _parse
from quant_platform_kit.portfolio_book.weights import build_v2_simplified_target_weights
from quant_platform_kit.risk.pilot_live_cap import _parse_state

from .ibkr_flex_source import FlexReport
from .v2_pilot_automatic import mandatory, monthly, select_book, sized
from .v2_pilot_baseline import BaselineState, initialized, load, matches, require
from .v2_pilot_close import closing_baselines, reconcile_close
from .v2_pilot_config import PilotRuntimeConfig
from .v2_pilot_coverage import TradeConfirmations
from .v2_pilot_day_roll import _unencumbered
from .v2_pilot_facts import OrderKeys, PilotBaseline, PilotSnapshot, _read_account
from .v2_pilot_flex import flex_readers
from .v2_pilot_market import PilotMarketDecision, read_pilot_market
from .v2_pilot_measurement import Measurement
from .v2_pilot_order_keys import order_readers
from .v2_pilot_plan import build_pilot_planner, scaling_decision
from .v2_pilot_quotes import QuoteEvidence, build_quote_reader
from .v2_pilot_run_lease import PilotStore
from .v2_pilot_signal_inputs import signal_date_for
from .v2_pilot_signal_state import SignalState, advance, load_signal
from .v2_pilot_signals import checkpoint_weights
from quant_platform_kit.risk import load_v2_policy
from .v2_pilot_runtime import PilotPlan
from .v2_pilot_wiring import PilotWiring
from .v2_pilot_wiring_config import PilotWiringError


@dataclass(frozen=True, slots=True, repr=False)
class ObserveRuntime:
    """Expose reads only. No IB handle, submission session, control, lease or stores."""

    config: PilotRuntimeConfig
    now: Callable[[], datetime]
    read_flex: Callable[[], FlexReport]
    read_trade_confirmations: Callable[[datetime, datetime], TradeConfirmations]
    read_baseline: Callable[[], BaselineState | None]
    read_signal: Callable[[], SignalState]
    read_cap: Callable[[], PilotRiskState]
    read_journal: Callable[[], dict[str, Any]]
    read_order_keys: Callable[[], OrderKeys]
    open_market: Callable[[QuoteEvidence], AbstractContextManager[PilotMarketDecision]]
    read_account: Callable[
        [PilotBaseline | None, datetime, PilotMarketDecision, OrderKeys, datetime],
        tuple[Any, dict[str, Decimal], bool],
    ]
    trend_off: bool = False


def build_observe_runtime(
    wiring: PilotWiring, *, now: Callable[[], datetime], environ: Mapping[str, str],
    monotonic: Callable[[], float] = time.monotonic,
) -> ObserveRuntime:
    ib = wiring.observe_broker()
    d, config = wiring.deployment, wiring.load_config(now())
    ns, limits = d.namespace, config.limits
    # Deployment isolation checked the configured object against the reports prefix.
    if d.fuse_uri != limits.fuse_source:
        raise PilotWiringError("fuse_binding_mismatch")
    source, = limits.allowed_quote_sources
    activity, confirmations = flex_readers(config.account_id, environ, bool(limits.books))
    keys, journal = order_readers(d, ib, now)

    def read_baseline() -> BaselineState | None:
        saved, _ = load(ns.baseline_state)
        if saved:
            require(saved.baseline.account_id == config.account_id)
            require(saved.registration_sha256 == d.registration_sha256)
            require(saved.max_observation_gap == d.max_observation_gap)
        return saved

    def read_signal() -> SignalState:
        tier = d.risk_tier
        if limits.books and read_cap().history["step"] == 2:
            tier = limits.lower_limits.risk_tier
        return load_signal(ns.signal_state, d.registration_sha256 or "", tier)[0]

    def read_cap() -> PilotRiskState:
        require(initialized(ns.capital_state))
        state = _parse(PilotStore(ns.capital_state).load()[0])
        root = submission_binding_digest({"broker": "ibkr", "account_id": config.account_id})
        require(state.account_root == "v1/" + root and state.account_key == d.binding.account_key)
        require(state.approval_id == limits.approval_id and state.initial_nav_usd == limits.initial_nav_usd)
        selected = limits.lower_limits if state.history and state.history["step"] == 2 else limits
        require(state.max_daily_loss_usd == selected.max_daily_loss_usd and not state.init_incomplete)
        require(state.execution_limits == _execution_limits(limits))
        require(_parse_state(state.guard).digest == limits.cap_record.digest)
        return state

    @contextmanager
    def open_market(evidence: QuoteEvidence) -> Iterator[PilotMarketDecision]:
        wiring.observe_broker()
        with build_quote_reader(ib, limits=limits, source=source, evidence=evidence) as read:
            yield read_pilot_market(ib, limits=limits, read_quote=read, utc_now=now, monotonic=monotonic)

    def read_account(old, at, market, order_keys, cutoff):
        wiring.observe_broker()
        return _read_account(ib, config, old, at, market.quotes, order_keys, cutoff, include_overnight=True)

    return ObserveRuntime(config, now, activity, confirmations, read_baseline, read_signal,
                          read_cap, journal, keys, open_market, read_account, d.trend_off)


def preview_roll(
    runtime: ObserveRuntime, saved: BaselineState, measurement: Measurement, book: dict[str, Any],
) -> tuple[list[PilotBaseline], PilotSnapshot, SignalState]:
    """Reconcile close evidence in memory. No recovery proof or guard is issued."""
    old, m, config = saved.baseline, measurement, runtime.config
    # Pending reservations live in the guard state, not in the journal's risk reservations.
    book["pending_reservations_reason"] = "PILOT_STATE_UNAVAILABLE"
    state = runtime.read_cap()
    book.update(pending_reservations=len(state.pending), pending_reservations_reason=None)
    journal = runtime.read_journal()
    require(not journal["circuit_breaker_open"] and not journal["risk_reservations"])
    require(all(a["certainty"] == "TERMINAL" for a in journal["attempts"].values()))
    signal = runtime.read_signal()
    staged = saved.staged
    recovered = staged is not None and matches(staged.candidate, state)
    if not recovered:
        require(matches(old, state) and (not staged or state.watermark == staged.old_watermark))
    candidates = closing_baselines(m, old, config) if old.trade_date <= m.through else []
    if not candidates:
        require(staged is None)
    facts = m.facts(config, candidates[-1] if candidates else old)
    for candidate in candidates:
        _unencumbered(state, candidate.trade_date)
        candidate = reconcile_close(m, config, old, state, journal, staged, candidate).candidate
        if not (recovered and signal.trade_date == candidate.trade_date):
            if state.history and not recovered:
                basis = _LossBasis(state.day_start_nav_usd, state.first_day, candidate.flow - old.flow,
                                   candidate.flow, candidate.day_start_nav_usd, None)
                state = schedule.observe(state, config.limits, basis, old.trade_date, m.now, close=True)
                state = replace(state, trade_date=candidate.trade_date, day_start_nav_usd=candidate.day_start_nav_usd)
            signal = advance(signal, candidate, ending_equity_usd=float(m.values["NetLiquidation"]),
                             history=state.history, limits=schedule.active(config.limits, state))
        # Only the first step may consume prior fills and a persisted stage.
        old, staged, recovered = candidate, None, False
        if not state.history:
            m = replace(m, executions={})
        state = replace(state, fills=(), filled_turnover_usd=Decimal(0), watermark=candidate.observed_at)
    require(signal.trade_date == old.trade_date == facts.exposure.trade_date)
    return candidates, _preview_book(m, config, facts, signal, state), signal


def _preview_book(m, config, facts, signal, state):
    settled = m.values["SettledCash"]
    available = settled - config.limits.cash_reserve_usd - config.limits.fee_buffer_usd
    snapshot = PilotSnapshot(facts, m.values["TotalCashValue"], settled, available, None)
    if state.history:
        outside = bool(m.positions.keys() - config.limits.allowed_symbols)
        h = dict(state.history, locked=bool(state.daily_latched_at or state.max_loss_latched_at))
        snapshot = sized(replace(snapshot, outside=outside, preview_history=h), schedule.active(config.limits, state), signal.funds)
    return snapshot


def preview_plan(
    config: PilotRuntimeConfig, snapshot: PilotSnapshot, signal: SignalState, *, trend_off: bool = False,
) -> dict[str, Any]:
    limits = config.limits
    scaling = scaling_decision(signal.scaling)
    day = signal_date_for(signal.trade_date)
    weights = checkpoint_weights(signal, snapshot, scaling, limits.substitution_table)
    if limits.books:
        plan = _preview_signed(signal, snapshot, limits, weights, scaling, trend_off)
    else:
        plan = build_pilot_planner(lambda *_: weights, trend_off=trend_off)(day, snapshot, limits, scaling)
    return dict(
        signal_date=day.isoformat(), regime_risk_on=signal.regime_risk_on,
        risk_action=scaling.action.value, lambda_eff=scaling.lambda_eff,
        rebalance=plan.rebalance, valid=plan.is_valid, reasons=list(plan.reason_codes),
        frozen_targets={k: str(v) for k, v in plan.frozen_targets.items()},
        targets={k: str(v) for k, v in plan.targets.items()},
        orders=[dict(symbol=o.symbol, side=o.side, quantity=o.quantity, order_type=o.order_type,
                     limit_price=o.limit_price, time_in_force=o.time_in_force) for o in plan.orders],
    )


def _preview_signed(signal, snapshot, limits, weights, scaling, trend_off):
    h = snapshot.preview_history
    limits = limits.lower_limits if h["step"] == 2 else limits
    if exit_plan := mandatory(snapshot, limits, h, None):
        return exit_plan
    if not (weights.is_valid and weights.rebalance and scaling.lambda_eff and snapshot.sizing_nav):
        return PilotPlan({}, {}, weights.is_valid, weights.reason_codes, (), rebalance=False)
    simple = build_v2_simplified_target_weights(spec=load_v2_policy(), regime_risk_on=signal.regime_risk_on,
                                               lambda_eff=scaling.lambda_eff)
    off = trend_off or h.get("trend_ended", False)
    targets, eligible, _ = select_book(weights.full_target_weights, simple, snapshot, limits, off, signal.book)
    return monthly(snapshot, limits, scaling, targets, eligible and not h["locked"], None)
