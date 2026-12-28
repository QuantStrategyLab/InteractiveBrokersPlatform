"""Recover each Flex close and observe the current book before publishing the day."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

from quant_platform_kit.common.pilot_reservations import PilotRecovery, PilotRiskFacts, PilotRiskState, blocking
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardRejected
from quant_platform_kit.risk.pilot_live_cap import _parse_state

from .v2_pilot_baseline import REVIEW, BaselineState, Stage, initialized, load, matches, require, save
from .v2_pilot_bound_guard import FlexCloseFacts, _BoundGuard
from .v2_pilot_baseline import continue_writer
from .v2_pilot_close import closing_baselines, reconcile_close
from .v2_pilot_config import PilotRuntimeConfig
from .v2_pilot_facts import PilotBaseline, _ET
from .v2_pilot_measurement import Measurement, measure
from .v2_pilot_rehearsal import PilotCycleResult, PilotReconciliation
from .v2_pilot_run_lease import track_writes
from .v2_pilot_runtime import PilotRuntime
from .v2_pilot_signal_state import SignalError, roll_signal

# Projected order costs affect admission only. The roll never requests a grant.
_PROJECTED = {"PILOT_DAILY_LOSS_LIMIT", "PILOT_MAX_LOSS_LIMIT"}


def require_clear_book(state: PilotRiskState, day: date, *, resuming: bool = False) -> None:
    require(not state.pending and not state.provisional_fills and not state.init_incomplete)
    require(state.history or not state.loss_evidence_stopped_at)
    require(state.history or not state.review_required or state.last_gap_at is not None)
    require(not state.pending_observations and not state.blocked_days)
    # Only a latch on the stored session strictly before the target can enter day recovery.
    # Resuming publication of today's confirmed baseline preserves today's locks without recovery.
    if state.daily_latched_at:
        require(state.daily_latched_on == state.trade_date)
        require(state.trade_date == day if resuming else state.trade_date < day)


def _unencumbered(state: PilotRiskState, day: date, *, rolling: bool = False, resuming: bool = False) -> None:
    require_clear_book(state, day, resuming=resuming)
    if not resuming:
        require(state.history or not state.max_loss_latched_at)
        require(rolling or not state.daily_latched_at)


def _confirmed(guard: _BoundGuard, stage: Stage, *, resuming: bool) -> None:
    state = guard.read_state()
    _unencumbered(state, stage.candidate.trade_date, resuming=resuming)
    require(guard._approved(state) and matches(stage.candidate, state))
    require(not state.review_required)
    require(not state.fills and not state.filled_turnover_usd)


def record_roll_gap(r: PilotRuntime, guard: _BoundGuard, m: Measurement) -> PilotRiskState:
    state = guard.read_state()
    # QPK checks elapsed time before comparing the review versions. Record
    # the actual interruption first, then read the persisted versions.
    if m.now - max(state.watermark, state.last_gap_at or state.watermark) > r.max_observation_gap:
        guard.record_observation_gap()
        state = guard.read_state()
        require(state.last_gap_at is not None)
    return state


def _recover_day(
    r: PilotRuntime, guard: _BoundGuard, m: Measurement, stage: Stage, facts: FlexCloseFacts,
) -> None:
    state = record_roll_gap(r, guard, m)
    _unencumbered(state, stage.candidate.trade_date, rolling=True)
    opened = m.sessions[stage.candidate.trade_date][0]
    require(state.watermark == stage.old_watermark and state.watermark < opened <= facts.covered_until <= m.now)
    reviewed = r.now()
    require(state.last_gap_at is None or state.last_gap_at < reviewed)
    proof = PilotRecovery(
        r.approval_id, state.trade_date, state.watermark, previous_close_nav_usd=stage.candidate.day_start_nav_usd,
        day_opened_on=stage.candidate.trade_date, day_opened_at=opened, gap_reconciled=True,
        daily_loss_recovery=guard._limits.daily_loss_recovery,
        previous_review_version=state.review_version, previous_stop_sequence=state.stop_sequence, reviewed_at=reviewed,
    )
    guard.session.require_writer_authority()
    # QPK strict settlement refuses the very gap this day proof reconciles.
    # No release IDs are supplied and QPK also requires an empty pending set.
    require(guard.read_state() == state)
    require(m.market.recheck is not None and m.market.recheck(r.now()) is None)
    reasons = guard.recover(facts=facts, recovery=proof).reasons
    require(not blocking(reasons, bool(state.history)))


def _step(
    r: PilotRuntime, config: PilotRuntimeConfig, guard: _BoundGuard, m: Measurement,
    saved: BaselineState, version: int, candidate: PilotBaseline, facts: PilotRiskFacts, journal: dict,
    *, reauthorizing: bool,
) -> tuple[BaselineState, int]:
    old, staged = saved.baseline, saved.staged
    state = guard.read_state()
    require(guard._approved(state) and old.trade_date == candidate.flex_through)
    recovered = staged is not None and matches(staged.candidate, state)
    final = candidate.trade_date == facts.exposure.trade_date
    resuming = recovered and final
    _unencumbered(state, candidate.trade_date, rolling=not recovered, resuming=resuming)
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
        unrealized = nav - config.limits.initial_nav_usd - candidate.flow - candidate.realized_offset_usd
        close = FlexCloseFacts(
            replace(facts.account, realized_pnl=candidate.realized_offset_usd, unrealized_pnl=unrealized),
            replace(facts.exposure, trade_date=candidate.trade_date, nav_usd=nav),
            replace(facts.loss, nav_usd=nav, day_start_nav_usd=nav, new_costs_usd=Decimal(0),
                    day_net_flow_usd=Decimal(0), pilot_net_flow_usd=candidate.flow,
                    realized_pnl_since_start=candidate.realized_offset_usd,
                    unrealized_pnl_since_start=unrealized),
            (), old.observed_at, interval=(old, candidate, facts.loss.nav_usd, facts.loss.pilot_net_flow_usd),
            covered_until=min(m.now, m.sessions[candidate.trade_date][1]),
        )
        _recover_day(r, guard, m, stage, close)
    _confirmed(guard, stage, resuming=resuming)
    require(initialized(r.namespace.capital_state))
    if final:
        # A retry measures a new sample, but coverage still starts at the staged opening.
        current = replace(facts, continuous_since=stage.candidate.observed_at)
        result = guard.observe_pilot_risk(facts=current)
        require(set(blocking(result.reasons, True)) <= _PROJECTED)
        if not reauthorizing:
            guard.trade.hold_lease = False
    if final and config.limits.books:
        _monthly_open(guard, m, stage.candidate, r.now())
    roll_signal(
        r.namespace.signal_state, saved.registration_sha256, r.risk_tier, stage.candidate, recovered, guard,
        ending_equity_usd=float(m.values["NetLiquidation"]),
    )
    published = replace(saved, baseline=stage.candidate, staged=None)
    return published, save(r.namespace.baseline_state, published, version, guard)


def _monthly_open(guard, m, candidate, now):
    state = guard.read_state()
    h = state.history
    day, previous = candidate.trade_date, candidate.flex_through
    opened, closed = m.sessions[day]
    cutoff = closed - timedelta(minutes=30)
    if (day.month != previous.month and "breach" in h and h["step"] == 1 and not h["ended"]
            and h["breach"]["day"] < day.isoformat() and opened <= now < cutoff
            and now < guard._limits.cap_record.valid_until):
        guard.monthly_open(day=day, prior_session=previous, opened=opened, cutoff=cutoff)


def roll_journal(guard: _BoundGuard) -> dict:
    journal = guard.session.read_state()
    require(not journal["circuit_breaker_open"] and not journal["risk_reservations"])
    require(all(a["certainty"] == "TERMINAL" for a in journal["attempts"].values()))
    return journal


def measure_roll(
    r: PilotRuntime, config: PilotRuntimeConfig, guard: _BoundGuard, day: date, old: PilotBaseline,
) -> Measurement:
    # Hold from the NAV request until _step persists the final day's observation.
    def start():
        guard.trade.hold_lease = True
        return guard.begin_sample(day, rolling=True) if config.limits.books else None

    return measure(r, config, day, old, before_sample=start)


def _closing_pages(m, old, config):
    if not m.windows:
        return [(m, b) for b in closing_baselines(m, old, config)]
    pages = []
    for through, report, ledger in (*m.windows, (m.through, m.report, m.ledger)):
        if through < old.trade_date:
            continue
        target = next(day for day in m.sessions if day > through)
        sessions = {d: times for d, times in m.sessions.items() if old.trade_date <= d <= target}
        page = replace(m, sessions=sessions, through=through, report=report, ledger=ledger)
        window = closing_baselines(page, old, config)
        if through < m.through:
            window[-1] = replace(window[-1], observed_at=sessions[target][0].astimezone(_ET))
        pages.extend((page, b) for b in window)
        old = window[-1]
    return pages


def _confirmed_flow(m, state, old, limits):
    h = state.history
    if h.get("confirmed"):
        return Decimal(h["confirmed"])
    prior = h.get("disputed", [])
    if not prior or prior[-1]["day"] != m.now.date().isoformat():
        return None
    sample = prior[-1]
    if sample.get("at") == h["sample"]["at"]:
        return None
    tags = ("TotalCashValue", "NetLiquidation", "UnrealizedPnL", "RealizedPnL")
    if all(Decimal(sample["values"][k]) == m.values[k] for k in tags):
        pnl = old.realized_offset_usd + m.values["UnrealizedPnL"] - old.initial_unrealized_usd
        return m.values["NetLiquidation"] - limits.initial_nav_usd - old.flow - pnl
    return None


def _roll(
    r: PilotRuntime, config: PilotRuntimeConfig, guard: _BoundGuard, day: date,
    saved: BaselineState, version: int, *, measurement: Measurement | None = None,
) -> None:
    old = saved.baseline
    pending = config.limits.books and guard.read_state().pending
    if not pending:
        journal = roll_journal(guard)
    m = measurement or measure_roll(r, config, guard, day, old)
    if old.ledger:
        m = replace(m, confirmed=_confirmed_flow(m, guard.read_state(), old, config.limits))
    pages = _closing_pages(m, old, config)
    facts = m.facts(config, pages[-1][1])
    if pending:
        from .v2_pilot_settlement import settle_prior

        settle_prior(r, guard, pages[0][0], old, pages[0][1], facts)
        journal = roll_journal(guard)
    track_writes()
    for page, candidate in pages:
        saved, version = _step(
            r, config, guard, page if candidate.ledger else m, saved, version, candidate, facts, journal, reauthorizing=measurement is not None,
        )
        # The first step reconciled every returned execution. None may
        # belong to a subsequent day in this order-free interval.
        if not candidate.ledger:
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


def _resume(guard, state):
    if state.history and state.pending_observations:
        state = guard.resume_sample()
    if state.pending_observations or state.blocked_days:
        guard.trade.hold_lease = True
        raise ValueError(REVIEW)
    require(guard._approved(state) and not state.init_incomplete)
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
        saved, version = continue_writer(r, saved, version, guard)
        state = _resume(guard, read_renewed_state(r, config, guard))
        require(bool(b.ledger) == bool(state.history))
        if b.trade_date == day:
            require(saved.staged is None and matches(b, state))
            return None
        if not state.history:
            require(not state.review_required or saved.staged is not None)
            require(not state.max_loss_latched_at or state.trade_date == day)
        _roll(r, config, guard, day, saved, version)
        return PilotCycleResult("completed", (), guard.trade.evidence())
    except SignalError as exc:
        return PilotCycleResult("blocked", exc.reasons, guard.trade.evidence(exc.reasons, interrupted=True))
    except SessionGuardRejected as exc:
        return guard.trade.blocked((exc.reason,))
    except Exception:
        return PilotCycleResult("blocked", (REVIEW,), guard.trade.evidence((REVIEW,), interrupted=True))
