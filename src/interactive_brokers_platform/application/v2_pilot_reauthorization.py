"""Owner recovery of a cumulative loss lock under the existing account lease."""

from dataclasses import replace
from datetime import date
from decimal import Decimal

from quant_platform_kit.common._account_run_lease import Lease
from quant_platform_kit.common.jsonio import strict_json_loads
from quant_platform_kit.common.pilot_reservations import PilotRecovery, PilotRiskFacts, PilotRiskState
from quant_platform_kit.common.runtime_control_client import PilotControlRejected
from quant_platform_kit.risk.pilot_live_cap import _parse_state

from .v2_pilot_baseline import initialized, load, matches, require
from .v2_pilot_bound_guard import _BoundGuard
from .v2_pilot_close import closing_baselines, reconcile_close
from .v2_pilot_day_roll import _roll, measure_roll, record_roll_gap, require_clear_book, roll_journal
from .v2_pilot_facts import PilotBaseline, _ET, collect_pilot_facts
from .v2_pilot_live_factory import _PilotCycle, verified_cycle
from .v2_pilot_market import read_pilot_market
from .v2_pilot_measurement import Measurement
from .v2_pilot_rehearsal import PilotCycleReceipt
from .v2_pilot_run_lease import run_with_lease, track_writes
from .v2_pilot_runtime import PilotRuntime
from .v2_pilot_status import PaperPermitDisabled
from .v2_pilot_trade_evidence import TradeEvidence
from .v2_pilot_wiring_config import REAUTHORIZATION


def _fresh_facts(cycle: _PilotCycle, baseline: PilotBaseline):
    r = cycle.r
    keys = r.read_order_keys()
    report = r.read_flex()
    with r.open_quotes(cycle.limits) as read:
        market = read_pilot_market(r.ib, limits=cycle.limits, read_quote=read, utc_now=r.now,
                                   monotonic=r.monotonic, checks=cycle.trade.checks)
        require(market.reason is None)
        snapshot = collect_pilot_facts(
            ib=r.ib, config=cycle.config, baseline=baseline, now=r.now(), flex_report=report,
            quotes=market.quotes, order_keys=keys,
        )
        require(not snapshot.unreported and market.recheck is not None and market.recheck(r.now()) is None)
        return snapshot.risk


def _require_stopped(cycle: _PilotCycle) -> None:
    try:
        cycle.control()
    except PilotControlRejected as exc:
        require(isinstance(exc, PaperPermitDisabled) or exc.reason == "PILOT_STOP_ACTIVE")
        return
    raise ValueError("PILOT_PERMIT_ENABLED")


def _overnight_facts(
    cycle: _PilotCycle, guard: _BoundGuard, old: PilotBaseline, state: PilotRiskState,
) -> tuple[Measurement, PilotRiskFacts]:
    config = cycle.config
    journal = roll_journal(guard)
    # The stored book still belongs to the locked day. A rebound on retry
    # must not replace a breach measured against the new opening.
    m = measure_roll(cycle.r, config, guard, cycle.day, old)
    candidates = closing_baselines(m, old, config)
    require_clear_book(state, candidates[0].trade_date)
    # Verify every close before changing approval. Only the first interval
    # can contain executions or settled fills from the locked session.
    book, interval, opening = state, m, old
    for candidate in candidates:
        reconcile_close(interval, config, opening, book, journal, None, candidate)
        opening = candidate
        interval = replace(interval, executions={})
        book = replace(book, fills=(), filled_turnover_usd=Decimal(0), watermark=candidate.observed_at)

    current = m.facts(config, candidates[-1])
    # Owner approval must pass today's limits before QPK can replace the locked
    # approval on the old book. This check never releases the roll hold.
    decision, _, _ = guard._evaluate_loss(current, cycle.r.now())
    require(not decision.reasons)
    # QPK reauthorizes the unchanged, reconciled session book. Mark it at
    # current prices and NAV, retaining its opening, fills and turnover.
    # Only the subsequent day proofs may advance that book.
    return m, replace(
        current, fills=state.fills, continuous_since=old.observed_at,
        exposure=replace(current.exposure, trade_date=state.trade_date, filled_turnover_usd=state.filled_turnover_usd),
        loss=replace(current.loss, first_day=state.first_day, day_start_nav_usd=state.day_start_nav_usd),
    )


def _recover(cycle: _PilotCycle) -> tuple[str, ...]:
    r, limits = cycle.r, cycle.limits
    cap = limits.cap_record
    evidence = strict_json_loads(r.read_document(REAUTHORIZATION))
    require(evidence == dict(
        schema_version=REAUTHORIZATION, approval_id=limits.approval_id,
        cap_record_digest=cap.digest, max_loss_reapproval=limits.max_loss_reapproval,
    ))
    saved, version = load(r.namespace.baseline_state)
    if saved is None or saved.registration_sha256 != r.registration_sha256:
        raise ValueError("PILOT_BASELINE_MISSING")
    require(saved.staged is None and saved.max_observation_gap == r.max_observation_gap)
    require(saved.baseline.trade_date <= cycle.day and initialized(r.namespace.capital_state))
    require(saved.baseline.account_id == cycle.config.account_id)
    guard = cycle._guard(saved.registration_sha256)
    state = guard.read_state()
    require(matches(saved.baseline, state) and state.max_loss_latched_at is not None)
    require(cap.replaces == _parse_state(state.guard).digest)
    predecessor = r.read_document(f"pilot-live-cap.v1.{cap.replaces}.json")
    _require_stopped(cycle)
    measurement = None
    if state.trade_date < cycle.day:
        measurement, facts = _overnight_facts(cycle, guard, saved.baseline, state)
        require(guard.read_state() == state)
    else:
        # Hold the lease if the quote recheck fails after sampling a new daily breach.
        cycle.trade.observation_pending = True
        facts = _fresh_facts(cycle, saved.baseline)
    track_writes()
    if measurement is not None:
        state = record_roll_gap(r, guard, measurement)
        recheck = measurement.market.recheck
        require(recheck is not None and recheck(r.now()) is None)
    proof = PilotRecovery(
        evidence["approval_id"], state.trade_date, state.watermark,
        max_loss_reapproval=evidence["max_loss_reapproval"],
        predecessor_json=predecessor,
    )
    result = guard.recover(facts=facts, recovery=proof)
    require(guard._approved(result.state) and result.state.max_loss_latched_at is None)
    if measurement is not None:
        _roll(r, cycle.config, guard, cycle.day, saved, version, measurement=measurement)
        # Only QPK can accept the successor's limits and confirm the day.
        cycle.trade.hold_lease = False
        return ()
    return result.reasons


def reauthorize(runtime: PilotRuntime, *, call_id: str) -> PilotCycleReceipt:
    day: date = runtime.now().astimezone(_ET).date()
    trade = TradeEvidence.start(runtime, call_id)

    def invoke(lease: Lease) -> PilotCycleReceipt:
        try:
            cycle = verified_cycle(runtime, lease, registration=True, capture_only=True, trade=trade)
            remaining = _recover(cycle)
        except Exception:
            reasons = ("PILOT_REAUTHORIZATION_FAILED",)
            return PilotCycleReceipt("blocked", reasons, trade.evidence(reasons, interrupted=True), day,
                                     runtime.approval_id, "", runtime.risk_tier, "", None)
        return PilotCycleReceipt("completed", remaining, trade.evidence(remaining), day, runtime.approval_id,
                                 cycle.limits.strategy_version, runtime.risk_tier, cycle.limits.calendar_version, None)

    return run_with_lease(runtime, day, "reauthorize", invoke, trade)
