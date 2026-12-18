"""Recover a verified day before any normal observation, claim or dispatch.

QPK recovery uses Flex closes for pilot losses. The daily signal uses
the roll's current broker NetLiquidation.
"""

from dataclasses import replace
from datetime import date
from decimal import Decimal

from quant_platform_kit.common.pilot_reservations import PilotRecovery, PilotRiskFacts, PilotRiskState
from quant_platform_kit.risk.pilot_live_cap import _parse_state

from .v2_pilot_baseline import REVIEW, BaselineState, Stage, initialized, load, matches, require, save
from .v2_pilot_bound_guard import FlexCloseFacts, _BoundGuard
from .v2_pilot_close import closing_baselines, reconcile_close
from .v2_pilot_config import PilotRuntimeConfig
from .v2_pilot_facts import PilotBaseline
from .v2_pilot_measurement import Measurement, measure
from .v2_pilot_rehearsal import PilotCycleResult, PilotReconciliation
from .v2_pilot_run_lease import track_writes
from .v2_pilot_runtime import PilotRuntime
from .v2_pilot_signal_state import SignalError, roll_signal


def _unencumbered(state: PilotRiskState, day: date) -> None:
    require(not state.pending and not state.provisional_fills and not state.init_incomplete)
    require(not state.daily_latched_at and not state.max_loss_latched_at and not state.loss_evidence_stopped_at)
    require(not state.review_required or state.last_gap_at is not None)
    require(all(item.trade_date < day for item in state.pending_observations))
    require(all(d < day for d in state.blocked_days))


def _confirmed(guard: _BoundGuard, stage: Stage) -> None:
    state = guard.read_state()
    _unencumbered(state, stage.candidate.trade_date)
    require(guard._approved(state) and matches(stage.candidate, state))
    require(not state.review_required and not state.pending_observations and not state.blocked_days)
    require(not state.fills and not state.filled_turnover_usd)


def _recover_day(
    r: PilotRuntime, guard: _BoundGuard, m: Measurement, stage: Stage, facts: FlexCloseFacts,
) -> None:
    state = guard.read_state()
    # QPK checks elapsed time before comparing the review versions. Record
    # the actual interruption first, then read the persisted versions.
    if m.now - max(state.watermark, state.last_gap_at or state.watermark) > r.max_observation_gap:
        guard.record_observation_gap()
        state = guard.read_state()
        require(state.last_gap_at is not None)
    _unencumbered(state, stage.candidate.trade_date)
    opened = m.sessions[stage.candidate.trade_date][0]
    require(state.watermark == stage.old_watermark and state.watermark < opened <= facts.covered_until <= m.now)
    reviewed = r.now()
    require(state.last_gap_at is None or state.last_gap_at < reviewed)
    proof = PilotRecovery(
        r.approval_id, state.trade_date, state.watermark, previous_close_nav_usd=stage.candidate.day_start_nav_usd,
        day_opened_on=stage.candidate.trade_date, day_opened_at=opened, gap_reconciled=True,
        previous_review_version=state.review_version, previous_stop_sequence=state.stop_sequence, reviewed_at=reviewed,
    )
    guard.session.require_writer_authority()
    # QPK strict settlement refuses the very gap this day proof reconciles.
    # No release IDs are supplied and QPK also requires an empty pending set.
    require(guard.read_state() == state)
    require(m.market.recheck is not None and m.market.recheck(r.now()) is None)
    require(not guard.recover(facts=facts, recovery=proof).reasons)


def _step(
    r: PilotRuntime, config: PilotRuntimeConfig, guard: _BoundGuard, m: Measurement,
    saved: BaselineState, version: int, candidate: PilotBaseline, facts: PilotRiskFacts, journal: dict,
) -> tuple[BaselineState, int]:
    old, staged = saved.baseline, saved.staged
    state = guard.read_state()
    require(guard._approved(state) and old.trade_date == candidate.flex_through)
    _unencumbered(state, candidate.trade_date)
    recovered = staged is not None and matches(staged.candidate, state)
    if not recovered:
        require(matches(old, state) and (not staged or state.watermark == staged.old_watermark))
    stage = reconcile_close(m, config, old, state, journal, staged, candidate)
    # A later recovery or publication failure cannot undo the verified close.
    guard.trade.reconciliation = PilotReconciliation(
        orders="matched", fills="matched", cash="matched", positions="matched",
        commissions="matched", corporate_actions="matched",
    )
    guard.trade.close_proofs.append((old.trade_date, stage.evidence_sha256))
    require(m.market.recheck is not None and m.market.recheck(r.now()) is None)
    if not staged:
        version = save(r.namespace.baseline_state, replace(saved, staged=stage), version, guard)
    if not recovered:
        nav = candidate.day_start_nav_usd
        unrealized = nav - config.limits.initial_nav_usd - candidate.realized_offset_usd
        close = FlexCloseFacts(
            replace(facts.account, unrealized_pnl=unrealized),
            replace(facts.exposure, trade_date=candidate.trade_date, nav_usd=nav),
            replace(facts.loss, nav_usd=nav, day_start_nav_usd=nav, new_costs_usd=Decimal(0),
                    unrealized_pnl_since_start=unrealized),
            (), old.observed_at, opening=old, covered_until=min(m.now, m.sessions[candidate.trade_date][1]),
        )
        _recover_day(r, guard, m, stage, close)
    _confirmed(guard, stage)
    require(initialized(r.namespace.capital_state))
    roll_signal(
        r.namespace.signal_state, saved.registration_sha256, r.risk_tier, stage.candidate, recovered, guard,
        ending_equity_usd=float(m.values["NetLiquidation"]),
    )
    published = replace(saved, baseline=stage.candidate, staged=None)
    return published, save(r.namespace.baseline_state, published, version, guard)


def _roll(
    r: PilotRuntime, config: PilotRuntimeConfig, guard: _BoundGuard, day: date,
    saved: BaselineState, version: int,
) -> None:
    old = saved.baseline
    journal = guard.session.read_state()
    require(not journal["circuit_breaker_open"] and not journal["risk_reservations"])
    require(all(a["certainty"] == "TERMINAL" for a in journal["attempts"].values()))
    m = measure(r, config, day, old)
    candidates = closing_baselines(m, old, config)
    facts = m.facts(config, candidates[-1])
    track_writes()
    for candidate in candidates:
        saved, version = _step(r, config, guard, m, saved, version, candidate, facts, journal)
        # The first step reconciled every returned execution. None may
        # belong to a subsequent day in this order-free interval.
        m = replace(m, executions={})
    require(saved.baseline.trade_date == day)


def read_renewed_state(r: PilotRuntime, config: PilotRuntimeConfig, guard: _BoundGuard) -> PilotRiskState:
    state = guard.read_state()
    previous = config.limits.cap_record.replaces
    if previous and previous == _parse_state(state.guard).digest:
        predecessor = r.read_document(f"pilot-live-cap.v1.{previous}.json")
        track_writes()
        guard.renew_cap(predecessor_json=predecessor)
        # Subsequent order writes use the normal unknown-outcome handling.
        track_writes(enabled=False)
        state = guard.read_state()
    return state


def prepare_day(r: PilotRuntime, config: PilotRuntimeConfig, guard: _BoundGuard, day: date) -> PilotCycleResult | None:
    try:
        saved, version = load(r.namespace.baseline_state)
        if saved is None:
            raise ValueError(REVIEW)
        require(saved.registration_sha256 == r.registration_sha256 and initialized(r.namespace.capital_state))
        require(saved.max_observation_gap == r.max_observation_gap)
        b = saved.baseline
        require(b.account_id == config.account_id and b.trade_date <= day)
        state = read_renewed_state(r, config, guard)
        require(guard._approved(state) and not state.init_incomplete)
        if b.trade_date == day:
            require(saved.staged is None and matches(b, state))
            return None
        _roll(r, config, guard, day, saved, version)
        return PilotCycleResult("completed", (), guard.trade.evidence())
    except SignalError as exc:
        return PilotCycleResult("blocked", exc.reasons, guard.trade.evidence(exc.reasons, interrupted=True))
    except Exception:
        return PilotCycleResult("blocked", (REVIEW,), guard.trade.evidence((REVIEW,), interrupted=True))
