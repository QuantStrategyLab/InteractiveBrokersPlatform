"""Owner-pinned registration and stale lease release. Neither can submit orders."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256

from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common._account_run_lease import AccountRunLease, Lease
from quant_platform_kit.common._execution_state_writer_identity import _check_pinned
from quant_platform_kit.common.account_domain import _time
from quant_platform_kit.common.execution_state import AccountSubmissionError
from quant_platform_kit.common.jsonio import canonical_json_bytes, strict_json_loads
from quant_platform_kit.common.pilot_reservations import PilotRiskState, _parse
from quant_platform_kit.risk.pilot_execution_limits import PilotExecutionLimits
from quant_platform_kit.risk.pilot_live_cap import PilotCapRecord, _parse_state

from .v2_pilot_baseline import REVIEW, BaselineState, amount, decode, encode, initialized, load, matches, require, save
from .v2_pilot_bound_guard import _BoundGuard
from .v2_pilot_baseline import continue_writer, writer
from .v2_pilot_day_roll import read_renewed_state
from .v2_pilot_facts import PilotBaseline, _ET
from .v2_pilot_live_factory import _PilotCycle, verified_cycle
from .v2_pilot_measurement import measure
from .v2_pilot_rehearsal import PilotCycleReceipt
from .v2_pilot_trade_evidence import TradeEvidence
from .v2_pilot_run_lease import PilotStore, _manager, run_with_lease, track_writes
from .v2_pilot_runtime import PilotRuntime
from .v2_pilot_signal_state import SignalState, save_signal
from .v2_pilot_wiring_config import REGISTRATION


def _document(
    r: PilotRuntime, b: PilotBaseline, measured_nav: Decimal, initial: SignalState, limits: PilotExecutionLimits,
) -> str:
    initial.validate()
    require(initial.trade_date == b.trade_date and initial.risk_tier == r.risk_tier)
    extra = {}
    if limits.trend is not None:
        extra = dict(trend=dict(limits.trend), substitution_digest=limits.substitution_digest)
    return canonical_json_bytes(dict(
        schema_version=REGISTRATION, initial_signal=initial.encode(), account_type="cash", approval_id=r.approval_id,
        max_observation_gap_seconds=r.max_observation_gap // timedelta(seconds=1),
        measured_nav_usd=format(measured_nav, "f"), **encode(b), **extra,
    )).decode()


def _check_nav(cycle: _PilotCycle, measured: Decimal) -> None:
    limits = cycle.limits
    require(measured > 0 and abs(measured - limits.initial_nav_usd) <= limits.pnl_tolerance_usd)


def capture(runtime: PilotRuntime, initial_signal: SignalState) -> str:
    """Read only. Registration repeats every check under the account lease."""
    cycle = verified_cycle(runtime, None, registration=True, capture_only=True)
    require(cycle.limits.cap_record.replaces is None)
    ns, day = runtime.namespace, cycle.day
    journal = _manager(runtime, "capture").journal.read_state()
    require(not journal["generation"] and load(ns.baseline_state)[0] is None)
    require(PilotStore(ns.signal_state).load() == (None, 0))
    require(cycle.cap.load()[0] is None and not initialized(ns.capital_state))
    m = measure(runtime, cycle.config, day, None)
    nav = m.values["NetLiquidation"]
    _check_nav(cycle, nav)
    b = PilotBaseline(
        ns.account_id, day, day, cycle.limits.initial_nav_usd, -m.values["RealizedPnL"],
        m.values["UnrealizedPnL"], m.through, m.now, m.values["TotalCashValue"], m.shares, frozenset(),
        dict(flow="0", entries={}, writer=writer(runtime, cycle.limits), retired=[]) if cycle.limits.books else None,
    )
    m.facts(cycle.config, b)
    return _document(runtime, b, nav, initial_signal, cycle.limits)


def _approved(cycle: _PilotCycle) -> tuple[BaselineState, SignalState]:
    r = cycle.r
    text = r.read_document(REGISTRATION)
    digest = sha256(text.encode()).hexdigest()
    require(digest == r.registration_sha256)
    data = strict_json_loads(text)
    b = decode({k: data[k] for k in PilotBaseline.__dataclass_fields__ if k in data})
    require(bool(cycle.limits.books) == (b.ledger is not None))
    require(r.now() < cycle.limits.cap_record.valid_until)
    if b.ledger:
        require(b.ledger == dict(flow="0", entries={}, writer=writer(r, cycle.limits), retired=[]))
    nav = amount(data["measured_nav_usd"])
    _check_nav(cycle, nav)
    initial = SignalState.decode(data["initial_signal"])
    require(text == _document(r, b, nav, initial, cycle.limits) and b.account_id == cycle.config.account_id)
    require(b.trade_date == b.pilot_start == cycle.day and b.observed_at <= r.now())
    require(b.day_start_nav_usd == cycle.limits.initial_nav_usd and not b.execution_ids)
    return BaselineState(b, digest, r.max_observation_gap), initial


def _existing(cycle: _PilotCycle, guard: _BoundGuard, expected: BaselineState) -> tuple[bool, PilotRiskState | None]:
    ns = cycle.r.namespace
    saved, _ = load(ns.baseline_state)
    cap, _ = cycle.cap.load()
    marker = initialized(ns.capital_state)
    journal = guard.session.read_state()
    require(not journal["attempts"] and not journal["circuit_breaker_open"])
    require(saved is None or saved.dump() == expected.dump())
    if cap is None:
        require(not marker and journal["generation"] == 0)
        return saved is not None, None
    require(saved is not None and marker)
    state = guard.read_state()
    require(matches(expected.baseline, state) and guard._approved(state))
    require(not state.pending and not state.fills and not state.provisional_fills)
    require(not state.pending_observations and not state.blocked_days and state.last_gap_at is None)
    require(not state.daily_latched_at and not state.max_loss_latched_at)
    require(not state.review_required or state.init_incomplete)
    return True, state


def _register(cycle: _PilotCycle) -> None:
    r = cycle.r
    approved, initial = _approved(cycle)
    b = approved.baseline
    guard = cycle._guard(approved.registration_sha256)
    exists, state = _existing(cycle, guard, approved)
    signal, generation = PilotStore(r.namespace.signal_state).load()
    if signal is None:
        require(generation == 0 and state is None)
    else:
        require(exists and signal == initial.dump(approved.registration_sha256))
    m = measure(r, cycle.config, cycle.day, None)
    _check_nav(cycle, m.values["NetLiquidation"])
    require(m.values["RealizedPnL"] == -b.realized_offset_usd)
    facts = m.facts(cycle.config, b)
    if state and not state.init_incomplete:
        return
    track_writes()
    if not exists:
        save(r.namespace.baseline_state, approved, 0, guard)
    if signal is None:
        save_signal(r.namespace.signal_state, initial, approved.registration_sha256, 0, guard)
    guard.session.require_writer_authority()
    require(m.market.recheck is not None and m.market.recheck(r.now()) is None)
    guard.initialize(approval_id=r.approval_id, facts=facts)
    if state:  # Only an incomplete initialization reaches this point.
        guard.observe_pilot_risk(facts=facts)
    _, confirmed = _existing(cycle, guard, approved)
    require(confirmed is not None and not confirmed.init_incomplete)


def pending_renewal(cap: PilotCapRecord, uri: str) -> bool:
    """Skip the lease on ordinary previews. Recheck the binding under the lease before any write."""
    if not cap.replaces:
        return False
    state = _parse(PilotStore(uri).load()[0])
    return _parse_state(state.guard).digest == cap.replaces


def _renew_registered(cycle: _PilotCycle) -> None:
    r = cycle.r
    saved, version = load(r.namespace.baseline_state)
    if saved is None or saved.registration_sha256 != r.registration_sha256:
        raise ValueError(REVIEW)
    require(saved.baseline.account_id == cycle.config.account_id and saved.max_observation_gap == r.max_observation_gap)
    require(initialized(r.namespace.capital_state))
    guard = cycle._guard(saved.registration_sha256)
    continue_writer(r, saved, version, guard)
    state = read_renewed_state(r, cycle.config, guard)
    require(guard._approved(state) and not state.init_incomplete)


def register(runtime: PilotRuntime, *, call_id: str | None = None, renewal_only: bool = False) -> PilotCycleReceipt:
    """Register once, or resume the exact approved first-day initialization."""
    day: date = runtime.now().astimezone(_ET).date()

    trade = TradeEvidence.start(runtime, call_id)

    def invoke(lease: Lease) -> PilotCycleReceipt:
        try:
            cycle = verified_cycle(runtime, lease, registration=True, capture_only=True, trade=trade)
            if renewal_only or cycle.limits.cap_record.replaces:
                _renew_registered(cycle)
            else:
                _register(cycle)
        except Exception:
            return PilotCycleReceipt("blocked", (REVIEW,), trade.evidence((REVIEW,), interrupted=True), day,
                                     runtime.approval_id, "", runtime.risk_tier, "", None)
        return PilotCycleReceipt("completed", (), trade.evidence(), day, runtime.approval_id, "",
                                 runtime.risk_tier, "", None)

    return run_with_lease(runtime, day, "renew" if renewal_only else "register", invoke, trade)


def _release_approval(manager: AccountRunLease, approval_json: str, pinned_digest: str) -> tuple[str, str]:
    """Mirror QPK release_stale's read-only checks before either fence write."""
    _check_pinned(approval_json, pinned_digest)
    approval = strict_json_loads(approval_json)
    _time(approval["released_by_owner_at"])
    record, version = manager._read()
    require(record["state"] == "held")
    head = manager._journal_head()
    require(approval == {
        "schema_version": "account-lease-release.v1", "account": manager.journal.account_root,
        "stale_run_id": record["run_id"], "stale_holder": record["holder"], "lease_version": version,
        "reconciled_head_sha256": head, "released_by_owner_at": approval["released_by_owner_at"],
        "old_revision_deleted": True,
    })
    return version, head


def release_stale_pilot_lease(runtime: PilotRuntime, approval_json: str, pinned_digest: str) -> None:
    """One-shot Owner operation. Reconcile again on any unconfirmed fence."""
    try:
        manager = _manager(runtime, "release_stale_pilot_lease")
        version, head = _release_approval(manager, approval_json, pinned_digest)
        ns = runtime.namespace
        stores = (PilotStore(ns.baseline_state), GcsPilotCapStateStore(ns.capital_state), PilotStore(ns.signal_state))
        # Snapshot all three before the first CAS. An absent object cannot fence a pending create.
        snapshots: list[tuple[GcsPilotCapStateStore, str, int]] = []
        for store in stores:
            text, generation = store.load()
            if text is None or generation <= 0:
                raise ValueError(REVIEW)
            snapshots.append((store, text, generation))
        for store, text, generation in snapshots:
            manager.journal.require_writer_authority()
            require(manager._read()[1] == version)
            require(store.compare_and_set(text, generation) is True)
        for store, text, generation in snapshots:
            current, fenced = store.load()
            require(current == text and fenced != generation)
        require(manager._journal_head() == head)
        manager.journal.require_writer_authority()
        manager.release_stale(approval_json, pinned_digest)
    except Exception as exc:
        raise AccountSubmissionError(REVIEW) from exc
