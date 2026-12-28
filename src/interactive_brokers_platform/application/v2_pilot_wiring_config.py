"""Strict deployment configuration for the IB pilot wiring.

Only names are read here. Values come from the protected deployment. Anything
missing, blank, unexpected or malformed is refused with a fixed reason code.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta
import os
import re

from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common._account_run_lease import lease_uri
from quant_platform_kit.common._execution_state_writer_identity import DeploymentWriterIdentity
from quant_platform_kit.common.execution_state import ExecutionMarkerStore, submission_binding_digest
from quant_platform_kit.common.jsonio import strict_json_loads
from quant_platform_kit.risk.pilot_live_cap import PilotCapBinding

from .v2_pilot_market import WINDOW_POLICY
from .v2_pilot_rehearsal import PilotNamespace

PREFIX = "IBKR_V2_PILOT_"
_ROUTE_ENV = frozenset(PREFIX + suffix for suffix in (
    "IMAGE_SHA256", "SUCCESSOR_SHA256", "TREND_OFF", "SETTLE_ONLY", "STATUS_ENABLED", "STATUS_SUBJECTS", "OPS_SUBJECTS",
    "REAUTHORIZE_ENABLED", "REAUTHORIZATION_SHA256",
    "REGISTER_ENABLED", "REGISTRATION_CANDIDATES",
    "OBSERVE_ENABLED", "OBSERVE_REPORTS", "OIDC_AUDIENCE", "CALLER_SUBJECTS", "RECEIPTS",
))
_ROUTE_SWITCHES = frozenset({PREFIX + "PAPER_ENABLED", PREFIX + "LIVE_ENABLED"})
LEGACY_PAPER_ROUTE_FLAGS = ("IBKR_V2_PAPER_AUTONOMOUS_ENABLED", "IBKR_V2_PAPER_EXECUTE_ENABLED")
LEGACY_PAPER_URIS = (
    "IBKR_V2_PAPER_STATE_GCS_URI", "IBKR_V2_PAPER_CLAIM_GCS_PREFIX", "IBKR_V2_PAPER_HALT_MARKER_GCS_URI",
)
SERVICE_MODES = {"pilot-paper": "paper", "pilot-live": "live"}
REGISTRATION = "pilot-baseline-registration.v1"
REAUTHORIZATION = "pilot-reauthorization.v1"
SUCCESSOR = "pilot-successor.v1"
APPROVED_DOCUMENTS = (SUCCESSOR, "pilot-live-cap.v1", "pilot-execution-limits.v1", REGISTRATION, REAUTHORIZATION)

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}")
_WRITER_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
# No empty or dot segments, so one object path has one spelling. The storage
# consumers strip slashes from the object prefix (QPK _parse_cloud_uri).
_GS_SCHEME = "gs://"
_GCS = re.compile(re.escape(_GS_SCHEME) + r"[a-z0-9][a-z0-9._-]*(?:/(?![.]{1,2}(?:/|$))[A-Za-z0-9._-]+)+/?")
_GCS_NAMESPACE_KEYS = frozenset({"execution_marker", "capital_state", "baseline_state", "signal_state"})
_ACCOUNT = {"paper": re.compile(r"DU[A-Z]?[0-9]+"), "live": re.compile(r"[UFI][0-9]+")}
_NAMESPACE_KEYS = ("gateway_session", "account_id", "trading_switch", "execution_marker", "capital_state", "stop_object", "baseline_state", "signal_state")
# (field, environment suffix, pattern). Order is the order of reading only.
_FIELDS = (
    ("window_policy", "WINDOW_POLICY", re.compile(re.escape(WINDOW_POLICY))),
    ("service_name", "SERVICE_NAME", _ID), ("strategy_id", "STRATEGY_ID", _ID),
    ("writer_namespace", "WRITER_NAMESPACE", _WRITER_PART), ("writer_generation", "WRITER_GENERATION", _WRITER_PART),
    ("lease_state", "LEASE_STATE", _GCS), ("account_type", "ACCOUNT_TYPE", re.compile("cash")),
    ("gap", "MAX_OBSERVATION_GAP_SECONDS", re.compile(r"[1-9][0-9]{0,12}")),
    ("spec_digest", "SPEC_DIGEST", _SHA256), ("account_key", "ACCOUNT_KEY", _ID),
    ("target_id", "TARGET_ID", _ID), ("approval_id", "APPROVAL_ID", _ID), ("risk_tier", "RISK_TIER", _ID),
    *((key, key.upper(), None) for key in _NAMESPACE_KEYS),  # Validated by mode in _namespace.
    ("approval_prefix", "APPROVAL_PREFIX", _GCS), ("cap_sha256", "CAP_SHA256", _SHA256),
    ("limits_sha256", "LIMITS_SHA256", _SHA256), ("fuse_uri", "FUSE_URI", _GCS),
    ("fuse_spec_digest", "FUSE_SPEC_DIGEST", _ID), ("fuse_producer_version", "FUSE_PRODUCER_VERSION", _ID),
    ("halt_marker_uri", "HALT_MARKER_URI", _GCS), ("peer_namespace", "PEER_NAMESPACE_JSON", None),
)
ENV_NAMES = frozenset(PREFIX + suffix for _, suffix, _ in _FIELDS) | _ROUTE_SWITCHES | {PREFIX + "REGISTRATION_SHA256"}
_BUILDING: ContextVar[bool] = ContextVar("pilot_deployment_building", default=False)


class PilotWiringError(ValueError):
    """``reason`` is a fixed code. ``field`` names the variable, never its value."""

    def __init__(self, reason: str, field_name: str = ""):
        super().__init__(f"{reason}:{field_name}" if field_name else reason)
        self.reason = reason
        self.field = field_name


@dataclass(frozen=True, repr=False)
class PilotDeployment:
    """Immutable. Built only by ``load_deployment``; the mode is never request-supplied."""

    mode: str
    service_name: str
    binding: PilotCapBinding
    target_id: str
    approval_id: str
    risk_tier: str
    namespace: PilotNamespace
    peer_namespace: PilotNamespace
    approval_prefix: str
    document_digests: tuple[tuple[str, str], ...]
    fuse_uri: str
    fuse_spec_digest: str
    fuse_producer_version: str
    halt_marker_uri: str
    writer_identity: DeploymentWriterIdentity
    lease_state: str
    max_observation_gap: timedelta
    registration_sha256: str | None
    observe_reports: str | None
    receipts: str | None
    registration_candidates: str | None
    trend_off: bool

    def __post_init__(self) -> None:
        # Direct construction and dataclasses.replace() both land here and are refused.
        if not _BUILDING.get():
            raise PilotWiringError("deployment_config_required")


def _valid_gcs(uri: str) -> bool:
    try:
        GcsPilotCapStateStore._parse_uri(uri.removesuffix("/"))
    except ValueError:
        return False
    return bool(_GCS.fullmatch(uri))


def _read(env: Mapping[str, str], suffix: str, pattern: re.Pattern[str] | None) -> str:
    name = PREFIX + suffix
    raw = env.get(name)
    if raw is None:
        raise PilotWiringError("missing", name)
    if not isinstance(raw, str) or not raw.strip() or raw != raw.strip():
        raise PilotWiringError("blank", name)
    if pattern is _GCS and not _valid_gcs(raw):
        raise PilotWiringError("malformed", name)
    if pattern is not None and not pattern.fullmatch(raw):
        raise PilotWiringError("malformed", name)
    return raw


def valid_permit_uri(value: object) -> bool:
    return isinstance(value, str) and not value.endswith("/") and _valid_gcs(value)


def _valid_namespace_value(key: str, value: object, *, legacy_peer: bool) -> bool:
    if key == "stop_object":
        if not legacy_peer or not isinstance(value, str) or value.startswith("gs://"):
            return valid_permit_uri(value)
    storage = key in _GCS_NAMESPACE_KEYS
    return (
        isinstance(value, str) and (_valid_gcs(value) if storage else bool(_ID.fullmatch(value)))
        and "//" not in value.removeprefix("gs://") and not value.endswith("/")
    )


def _namespace(values: Mapping[str, str], mode: str, name: str | None = None) -> PilotNamespace:
    """``name`` is the variable to blame; own namespaces blame the exact failing key."""
    def blame(key: str) -> str:
        return name or PREFIX + key.upper()

    if set(values) != set(_NAMESPACE_KEYS):
        raise PilotWiringError("malformed", name or PREFIX + "NAMESPACE")
    # Existing PAPER deployments may identify their LIVE peer by a legacy stop ID.
    for key in _NAMESPACE_KEYS:
        if not _valid_namespace_value(key, values[key], legacy_peer=name is not None and mode == "live"):
            raise PilotWiringError("malformed", blame(key))
    if not _ACCOUNT[mode].fullmatch(values["account_id"]):
        raise PilotWiringError("account_invalid", blame("account_id"))
    return PilotNamespace(**{key: values[key] for key in _NAMESPACE_KEYS})


def _peer(text: str, mode: str) -> PilotNamespace:
    name = PREFIX + "PEER_NAMESPACE_JSON"
    try:
        values = strict_json_loads(text)
    except ValueError:
        raise PilotWiringError("malformed", name) from None
    if not isinstance(values, dict):
        raise PilotWiringError("malformed", name)
    return _namespace(values, "live" if mode == "paper" else "paper", name)


def _norm(value: str) -> str:
    """The consumers' form: slashes around the object path are not significant."""
    if not value.startswith("gs://"):
        return value.casefold()
    return "gs://" + "/".join(part for part in value[5:].split("/") if part).casefold()


def _overlap(a: str, b: str) -> bool:
    a, b = _norm(a), _norm(b)
    if a == b:
        return True
    return a.startswith("gs://") and b.startswith("gs://") and (a.startswith(b + "/") or b.startswith(a + "/"))


def _require_disjoint(values: list[str]) -> None:
    if any(_overlap(a, b) for i, a in enumerate(values) for b in values[i + 1:]):
        raise PilotWiringError("namespace_overlap")


def _check_isolation(env: Mapping[str, str], mode: str, own: list[str], peer: list[str]) -> None:
    """All pilot identifiers differ pairwise, PAPER and LIVE are disjoint, and the old route is apart."""
    _require_disjoint(own + peer)
    if mode == "paper" and any(
        (env.get(flag) or "").strip().lower() not in ("", "false") for flag in LEGACY_PAPER_ROUTE_FLAGS
    ):
        raise PilotWiringError("legacy_paper_route_active")
    legacy = [env[name] for name in LEGACY_PAPER_URIS if env.get(name)]
    if uri := env.get("IBKR_V2_PAPER_STATE_GCS_URI"):
        legacy.append(uri + ".scaling.json")
    if any(_overlap(item, other) for item in legacy for other in own + peer):
        raise PilotWiringError("legacy_namespace_overlap")


def _resources(namespace: PilotNamespace) -> list[str]:
    return [*(getattr(namespace, key) for key in _NAMESPACE_KEYS), namespace.capital_state + ".initialized"]


def _check_resources(env: Mapping[str, str], raw: Mapping[str, str], mode: str,
                     namespace: PilotNamespace, peer: PilotNamespace) -> None:
    own = _resources(namespace) + [raw[key] for key in (
        "approval_prefix", "fuse_uri", "halt_marker_uri", "writer_namespace", "writer_generation",
    )]
    own.extend(raw[key] for key in ("reports", "receipts", "candidates") if key in raw)
    other = _resources(peer)
    _check_isolation(env, mode, own, other)
    # QPK stores exactly one lease below the account journal prefix. Only this
    # parent/child pair can overlap. A different object would split exclusion.
    own.remove(namespace.execution_marker)
    _check_isolation(env, mode, [*own, raw["lease_state"]], other)
    store = ExecutionMarkerStore(local_dir=None, cloud_prefix_uri=namespace.execution_marker)
    root = "v1/" + submission_binding_digest({"broker": "ibkr", "account_id": namespace.account_id})
    if raw["lease_state"] != lease_uri(store, root):
        raise PilotWiringError("lease_binding_mismatch", PREFIX + "LEASE_STATE")


def _output_prefix(env: Mapping[str, str], suffix: str) -> str:
    prefix = _read(env, suffix, _GCS)
    if not prefix.endswith("/"):
        raise PilotWiringError("malformed", PREFIX + suffix)
    return prefix


def _output_prefixes(env: Mapping[str, str], mode: str) -> dict[str, str]:
    prefixes = {}
    observe = env.get(PREFIX + "OBSERVE_ENABLED") == "true"
    if observe and mode != "paper":
        raise PilotWiringError("readonly_paper_required")
    if observe or PREFIX + "OBSERVE_REPORTS" in env:
        prefixes["reports"] = _output_prefix(env, "OBSERVE_REPORTS")
    registration = env.get(PREFIX + "REGISTER_ENABLED") == "true"
    pinned = PREFIX + "REGISTRATION_SHA256" in env
    if (registration and not pinned) or PREFIX + "REGISTRATION_CANDIDATES" in env:
        prefixes["candidates"] = _output_prefix(env, "REGISTRATION_CANDIDATES")
    execute = env.get(PREFIX + mode.upper() + "_ENABLED") == "true"
    reauthorize = env.get(PREFIX + "REAUTHORIZE_ENABLED") == "true"
    status = env.get(PREFIX + "STATUS_ENABLED") == "true"
    if status or execute or reauthorize or (registration and pinned) or PREFIX + "RECEIPTS" in env:
        prefixes["receipts"] = _output_prefix(env, "RECEIPTS")
    return prefixes


def _approval_pins(env: Mapping[str, str]) -> dict[str, str]:
    reauthorize = env.get(PREFIX + "REAUTHORIZE_ENABLED") == "true"
    pins = {}
    if PREFIX + "SUCCESSOR_SHA256" in env:
        pins["successor"] = _read(env, "SUCCESSOR_SHA256", _SHA256)
    for name in ("registration", "reauthorization"):
        suffix = name.upper() + "_SHA256"
        if reauthorize or PREFIX + suffix in env:
            pins[name] = _read(env, suffix, _SHA256)
    return pins


def caller_subjects(env: Mapping[str, str]) -> tuple[set[str], set[str], set[str]]:
    status_enabled = env.get(PREFIX + "STATUS_ENABLED") == "true"
    required = status_enabled or any(env.get(PREFIX + route + "_ENABLED") == "true"
                                     for route in ("REGISTER", "REAUTHORIZE"))

    def parse(suffix: str, required: bool) -> set[str]:
        if not required and PREFIX + suffix not in env:
            return set()
        entries = _read(env, suffix, None).split(",")
        if any(not _ID.fullmatch(value) for value in entries):
            raise PilotWiringError("malformed", PREFIX + suffix)
        return set(entries)

    scheduler = parse("CALLER_SUBJECTS", required)
    ops = parse("OPS_SUBJECTS", required)
    status = parse("STATUS_SUBJECTS", status_enabled)
    if scheduler & ops or scheduler & status or ops & status:
        raise PilotWiringError("caller_subjects_overlap")
    return scheduler, ops, status


def load_deployment(environ: Mapping[str, str] | None = None) -> PilotDeployment:
    """Parse the whole wiring configuration or raise ``PilotWiringError``."""
    env = os.environ if environ is None else environ
    unexpected = sorted(name for name in env if name.startswith(PREFIX) and name not in ENV_NAMES | _ROUTE_ENV)
    if unexpected:
        raise PilotWiringError("unexpected_variable", unexpected[0])
    caller_subjects(env)
    raw = {name: _read(env, suffix, pattern) for name, suffix, pattern in _FIELDS}
    raw.update(_approval_pins(env))
    if PREFIX + "TREND_OFF" in env:
        raw["trend_off"] = _read(env, "TREND_OFF", re.compile("true|false"))
    mode = SERVICE_MODES.get(raw["service_name"])
    if mode is None:
        raise PilotWiringError("service_name_invalid", PREFIX + "SERVICE_NAME")
    raw.update(_output_prefixes(env, mode))
    namespace = _namespace({key: raw[key] for key in _NAMESPACE_KEYS}, mode)
    peer = _peer(raw["peer_namespace"], mode)
    prefix = raw["approval_prefix"]
    if not prefix.endswith("/"):
        raise PilotWiringError("malformed", PREFIX + "APPROVAL_PREFIX")
    for suffix, key in (("FUSE_URI", "fuse_uri"), ("HALT_MARKER_URI", "halt_marker_uri"), ("LEASE_STATE", "lease_state")):
        if raw[key].endswith("/"):
            raise PilotWiringError("malformed", PREFIX + suffix)
    _check_resources(env, raw, mode, namespace, peer)
    token = _BUILDING.set(True)
    try:
        return _build(raw, mode, namespace, peer)
    finally:
        _BUILDING.reset(token)


def _build(raw: Mapping[str, str], mode: str, namespace: PilotNamespace, peer: PilotNamespace) -> PilotDeployment:
    prefix = raw["approval_prefix"]
    pins = [("pilot-live-cap.v1", raw["cap_sha256"]), ("pilot-execution-limits.v1", raw["limits_sha256"])]
    if "successor" in raw:
        pins.append((SUCCESSOR, raw["successor"]))
    if "registration" in raw:
        pins.append((REGISTRATION, raw["registration"]))
    if "reauthorization" in raw:
        pins.append((REAUTHORIZATION, raw["reauthorization"]))
    return PilotDeployment(
        mode, raw["service_name"], PilotCapBinding(raw["strategy_id"], raw["spec_digest"], "ibkr", raw["account_key"]),
        raw["target_id"], raw["approval_id"], raw["risk_tier"], namespace, peer, prefix,
        tuple(pins),
        raw["fuse_uri"], raw["fuse_spec_digest"], raw["fuse_producer_version"], raw["halt_marker_uri"],
        DeploymentWriterIdentity(raw["writer_namespace"], raw["service_name"], raw["writer_generation"]),
        raw["lease_state"], timedelta(seconds=int(raw["gap"])), raw.get("registration"), raw.get("reports"),
        raw.get("receipts"), raw.get("candidates"), raw.get("trend_off") == "true",
    )
