"""Read-only status ports shared by registration, roll and the pilot cycle."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from importlib.metadata import version
from threading import Lock
from typing import TYPE_CHECKING, TypedDict

from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common.jsonio import strict_json_loads
from quant_platform_kit.common.runtime_control_client import DEFAULT_TIMEOUT_SECONDS, PilotControlPermit, PilotControlRejected
from quant_platform_kit.markets.sessions import resolve_market_session
from quant_platform_kit.risk.fuse_readback_store import PilotFuseRejected, PilotFuseSource
from quant_platform_kit.risk.pilot_execution_limits import PilotExecutionLimits

from .ibkr_flex_source import FlexReport
from .v2_pilot_baseline import load
from .v2_pilot_coverage import TradeConfirmations
from .v2_pilot_facts import OrderKeys, _ET
from .v2_pilot_flex import flex_readers
from .v2_pilot_order_keys import order_key_reader
from .v2_pilot_storage import storage_client
from .v2_pilot_trade_evidence import revisions
from .v2_pilot_wiring_config import PilotDeployment, PilotWiringError

if TYPE_CHECKING:
    from .v2_pilot_wiring import PilotWiring


class PilotStatusInputs(TypedDict):
    read_flex: Callable[[], FlexReport]
    read_trade_confirmations: Callable[[datetime, datetime], TradeConfirmations]
    read_order_keys: Callable[[], OrderKeys]
    fuse: PilotFuseSource
    paper_permit: Callable[[], PilotControlPermit] | None
    live_permit: Callable[[], PilotControlPermit] | None
    max_observation_gap: timedelta


_SOURCES: dict[str, PilotFuseSource] = {}
_LOCK = Lock()


@lru_cache(maxsize=8)
def session_state(day: date, calendar_version: str) -> str:
    if calendar_version != version("pandas_market_calendars"):
        raise PilotFuseRejected("FUSE_STATE_CALENDAR_VERSION_MISMATCH")
    window, error = resolve_market_session(calendar_name="NYSE", now=datetime.combine(day, time(12), _ET))
    if error or not window or window.market_open.astimezone(_ET).date() != day:
        raise PilotFuseRejected("FUSE_STATE_SOURCE_INVALID")
    close = window.market_close.astimezone(_ET)
    if close.date() != day or close.time() not in (time(13), time(16)):
        raise PilotFuseRejected("FUSE_STATE_SOURCE_INVALID")
    return "half_day" if close.time() == time(13) else "regular"


def fuse_source(wiring: PilotWiring, limits: PilotExecutionLimits, day: date) -> PilotFuseSource:
    d = wiring.deployment
    ns = d.namespace
    if d.binding != limits.cap_record.binding or d.fuse_uri != limits.fuse_source:
        raise PilotWiringError("fuse_binding_mismatch")
    age = int(limits.max_fuse_age_seconds)
    if age < 1 or age != limits.max_fuse_age_seconds:
        raise PilotWiringError("fuse_age_invalid")
    state = session_state(day, limits.calendar_version)
    saved, _ = load(ns.baseline_state)
    if saved and (saved.baseline.account_id != ns.account_id or saved.registration_sha256 != d.registration_sha256
                  or saved.max_observation_gap != d.max_observation_gap):
        raise PilotWiringError("baseline_binding_mismatch")
    read = wiring.read_object
    with _LOCK:
        source = _SOURCES.get(ns.account_id)
        if source is None:
            source = PilotFuseSource(
                d.fuse_uri, lambda bucket, obj: read(f"gs://{bucket}/{obj}"),
                d.fuse_spec_digest, limits.calendar_version, d.fuse_producer_version, state,
                age,
            )
            _SOURCES[ns.account_id] = source
        elif (source.uri, source.spec_digest, source.calendar_version, source.producer_version,
              source.max_fuse_age_seconds) != (d.fuse_uri, d.fuse_spec_digest, limits.calendar_version,
                                              d.fuse_producer_version, limits.max_fuse_age_seconds):
            raise PilotWiringError("fuse_binding_mismatch")
        source.session_state = state
        return source


def _permit(text: str, mode: str = "paper") -> tuple[int, bool]:
    raw = strict_json_loads(text)
    if set(raw) != {"schema_version", "enabled", "stop_revision"} or raw["schema_version"] != f"pilot-{mode}-permit.v1":
        raise PilotControlRejected()
    revision, enabled = raw["stop_revision"], raw["enabled"]
    if type(revision) is not int or revision < 1 or type(enabled) is not bool:
        raise PilotControlRejected()
    return revision, enabled


# Remember disabled generations too. Rebuilding the reader cannot reset the stop.
_STOPS: dict[str, tuple[int, int, bool, datetime]] = {}


class PermitDisabled(PilotControlRejected):
    """An authenticated disabled object retains the ordinary rejection code."""


class PaperPermitDisabled(PermitDisabled):
    """Confirmed stop for Owner recovery, with the ordinary PAPER refusal code."""


def paper_permit_reader(d: PilotDeployment, now: Callable[[], datetime]) -> Callable[[], PilotControlPermit]:
    if d.mode != "paper":
        raise PilotWiringError("paper_permit_mode")
    return permit_reader(d, now)


def permit_reader(d: PilotDeployment, now: Callable[[], datetime]) -> Callable[[], PilotControlPermit]:
    uri = d.namespace.stop_object
    GcsPilotCapStateStore._parse_uri(uri)

    def read() -> PilotControlPermit:
        try:
            with _LOCK:
                as_of = now()
                store = GcsPilotCapStateStore(uri, client_factory=storage_client)
                text, generation = store.load()  # download uses if_generation_match
                if text is None or type(generation) is not int or generation < 1:
                    raise PilotControlRejected()
                revision, enabled = _permit(text, d.mode)
                prior = _STOPS.get(uri)
                if prior is None or generation != prior[0]:
                    if prior and revision <= prior[1]:
                        raise PilotControlRejected()
                    _STOPS[uri] = (generation, revision, enabled, as_of)
                elif (revision, enabled) != prior[1:3]:
                    raise PilotControlRejected()
                if not enabled:
                    if d.mode == "paper":
                        raise PaperPermitDisabled()
                    raise PermitDisabled()
                return PilotControlPermit(
                    "ibkr", d.binding.account_key, d.target_id, d.binding.strategy_id, d.risk_tier,
                    generation, revision, revision, as_of, _STOPS[uri][3],
                )
        except PermitDisabled:
            raise
        except Exception:
            raise PilotControlRejected() from None

    return read


def verify_permit(r, batch: PilotControlPermit | None, console: PilotControlPermit | None, checks) -> PilotControlPermit:
    read = r.live_permit if r.control_env is not None else r.paper_permit
    if read is None:
        raise PilotControlRejected()
    permit = read()
    if not isinstance(permit, PilotControlPermit):
        raise PilotControlRejected()
    revisions(checks, console or permit)
    if (abs(r.now() - permit.as_of) > timedelta(seconds=DEFAULT_TIMEOUT_SECONDS)
            or permit.updated_at > permit.as_of or min(permit.revision, permit.stop_revision) < 1
            or (permit.platform, permit.account, permit.target_id, permit.strategy_profile, permit.risk_tier)
            != ("ibkr", r.binding.account_key, r.target_id, r.binding.strategy_id, r.risk_tier)
            or (batch and (permit.revision, permit.risk_revision, permit.stop_revision, permit.updated_at)
                != (batch.revision, batch.risk_revision, batch.stop_revision, batch.updated_at))):
        raise PilotControlRejected()
    return permit


def status_inputs(wiring: PilotWiring, now: Callable[[], datetime], env: Mapping[str, str]) -> PilotStatusInputs:
    """Keyword arguments for PilotRuntime. LIVE control credentials stay with the caller."""
    d, instant = wiring.deployment, now()
    limits = wiring.load_config(instant).limits
    activity, confirmations = flex_readers(d.namespace.account_id, env, bool(limits.books))
    return PilotStatusInputs(
        read_flex=activity, read_trade_confirmations=confirmations,
        read_order_keys=order_key_reader(d, wiring.broker(), now),
        fuse=fuse_source(wiring, limits, instant.astimezone(_ET).date()),
        paper_permit=permit_reader(d, now) if d.mode == "paper" else None,
        live_permit=permit_reader(d, now) if d.mode == "live" else None,
        max_observation_gap=d.max_observation_gap,
    )
