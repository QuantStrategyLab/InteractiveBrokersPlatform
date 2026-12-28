"""Publish one independent, account-bound observation of the pilot loss locks."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path

from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common.execution_state import (
    AccountSubmissionSession, ExecutionMarkerStore, submission_binding_digest,
)
from quant_platform_kit.common.jsonio import canonical_json_bytes, strict_json_loads
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard, PilotRiskState
from quant_platform_kit.markets.sessions import resolve_market_session
from quant_platform_kit.risk.pilot_execution_limits import PilotExecutionLimits

from .v2_pilot_facts import _ET
from .v2_pilot_route_auth import authenticate_scheduler
from .v2_pilot_status import session_state
from .v2_pilot_wiring import PilotWiring
from .v2_pilot_wiring_config import PilotWiringError, load_deployment

PRODUCER_VERSION = "pilot-fuse-producer.v1"
SPEC_PATH = Path(__file__).resolve().parents[3] / "config" / "pilot-fuse-spec.v1"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _read_state(wiring: PilotWiring, limits: PilotExecutionLimits) -> PilotRiskState:
    d = wiring.deployment
    ns, binding = d.namespace, d.binding
    # QPK requires both digests even for journal reads. No writer identity or lease.
    session = AccountSubmissionSession(
        ExecutionMarkerStore(local_dir=None, cloud_prefix_uri=ns.execution_marker),
        broker=binding.broker, account_id=ns.account_id, owner_id=binding.strategy_id,
        profile=binding.strategy_id, intent_id=submission_binding_digest({"observe": PRODUCER_VERSION}),
        release_id=d.fuse_spec_digest,
    )
    guard = PilotReservationGuard(
        session=session, limits=limits, load_record=lambda: wiring.read_document("pilot-live-cap.v1"),
        state_store=GcsPilotCapStateStore(ns.capital_state),
        initialized_store=GcsPilotCapStateStore(ns.capital_state + ".initialized"),
        max_observation_gap=d.max_observation_gap,
    )
    return guard.read_state()


def _loss_only(state):
    return (state.history and not state.history.get("disputed") and not state.history.get("sample")
            and not state.review_required and not state.init_incomplete
            and not state.loss_evidence_stopped_at and not state.blocked_days and not state.pending_observations)


def _scheduled_fuse(state, armed, tripped):
    if not armed or not _loss_only(state):
        return False, True, "GUARD_UNREADABLE"
    return True, tripped, "LOSS_LOCK_REDUCE_ONLY" if tripped else None


def _observe(wiring: PilotWiring, limits: PilotExecutionLimits, day: date) -> tuple[bool, bool, str | None]:
    try:
        state = _read_state(wiring, limits)
        cap = limits.cap_record
        armed = (cap.binding == wiring.deployment.binding and state.account_key == cap.binding.account_key
                 and limits.max_daily_loss_usd > 0 and cap.max_loss > 0)
        tripped = (state.max_loss_latched_at is not None or state.daily_latched_on == day
                   or state.loss_evidence_stopped_at is not None or state.review_required or state.init_incomplete)
        if getattr(limits, "lower_limits", None):
            return _scheduled_fuse(state, armed, tripped)
        return armed, tripped or not armed, None if armed else "LOSS_LIMITS_UNBOUND"
    except PilotCapRejected:
        return False, True, "GUARD_UNREADABLE"
    except Exception:
        return False, True, "OBSERVATION_FAILED"


def _document(wiring: PilotWiring, limits: PilotExecutionLimits, now: datetime,
              day: date, session: str, valid_until: datetime) -> str:
    d = wiring.deployment
    binding = d.binding
    armed, blocked, reason = _observe(wiring, limits, day)
    common = dict(trade_date=day.isoformat(), calendar_version=limits.calendar_version,
                  spec_digest=d.fuse_spec_digest)
    record = dict(**common, session_allowed=True, session_state=session, fuse_latched=blocked,
                  fuse_level="L1" if blocked else "L0", blocks_orders=blocked, blocks_eligibility=blocked)
    evidence = dict(
        **common, account_key=binding.account_key, broker=binding.broker, strategy_id=binding.strategy_id,
        strategy_spec_digest=binding.spec_digest, producer_version=PRODUCER_VERSION,
        enforcement_mode="enforce", loss_breakers_armed=armed, generated_at=now.isoformat(),
        valid_until=valid_until.isoformat(), readback=record,
    )
    if reason:
        evidence["reason"] = reason
    return canonical_json_bytes(evidence).decode("utf-8")


def publish(wiring: PilotWiring, now: datetime) -> None:
    """One CAS attempt. A later invocation must sample everything again."""
    window, error = resolve_market_session(calendar_name="NYSE", now=now)
    if error:
        raise PilotWiringError("fuse_calendar_unavailable")
    if window is None or not window.is_open_at(now):
        return
    day = window.market_open.astimezone(_ET).date()
    d = wiring.deployment
    if d.fuse_producer_version != PRODUCER_VERSION or d.fuse_spec_digest != sha256(SPEC_PATH.read_bytes()).hexdigest():
        raise PilotWiringError("fuse_pin_mismatch")
    limits = wiring.load_config(now).limits
    age = int(limits.max_fuse_age_seconds)
    if d.fuse_uri != limits.fuse_source or age < 1 or age != limits.max_fuse_age_seconds:
        raise PilotWiringError("fuse_source_invalid")
    session = session_state(day, limits.calendar_version)

    # Fence the observation before reading the guard. A delayed healthy sample
    # must never overwrite an intervening trip, even across process restarts.
    store = GcsPilotCapStateStore(d.fuse_uri)
    current, generation = store.load()
    if current is not None and datetime.fromisoformat(strict_json_loads(current)["generated_at"]) >= now:
        raise PilotWiringError("fuse_timestamp_not_increasing")
    valid_until = min(now + timedelta(seconds=age), window.market_close)
    document = _document(wiring, limits, now, day, session, valid_until)
    if _utc_now() >= window.market_close:
        return
    if store.compare_and_set(document, generation) is not True or store.load()[0] != document:
        raise PilotWiringError("fuse_write_unconfirmed")


def handle_pilot_fuse() -> tuple[str, int]:
    if not authenticate_scheduler():
        return "Forbidden", 403
    try:
        publish(PilotWiring(load_deployment()), _utc_now())
    except Exception:
        return "FUSE publication failed", 503
    return "OK", 200
