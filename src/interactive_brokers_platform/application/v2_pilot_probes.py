"""Clock, Gateway heartbeat and central halt marker for pilot and paper calls."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import os
from time import perf_counter

from quant_platform_kit.common.observability_contracts import build_broker_heartbeat_observation

LOGGER = logging.getLogger("interactive_brokers_platform.application.v2_paper_execute_route")
HALT_MARKER_GCS_URI_ENV = "IBKR_V2_PAPER_HALT_MARKER_GCS_URI"
PAPER_PORTS = frozenset({4002, 7497})
_GCS_PREFIX = "gs:" + "//"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _observation(source, latency):
    return build_broker_heartbeat_observation(source, "ok", _utc_now(), latency)


def vps_probe_heartbeat(started: float) -> dict[str, object]:
    """Measure QPK's TCP preflight and Gateway login once per connection."""
    return _observation("vps_probe", (perf_counter() - started) * 1000)


def _halt_marker_location(uri: str | None = None) -> tuple[str, str] | None:
    raw = os.environ.get(HALT_MARKER_GCS_URI_ENV) if uri is None else uri
    if not isinstance(raw, str) or not raw.startswith(_GCS_PREFIX):
        return None
    if any(character in raw for character in (" ", "\t", "\n", "\r", "?", "#")):
        return None
    bucket, _, blob = raw[len(_GCS_PREFIX):].partition("/")
    return (bucket, blob) if bucket and blob and not blob.startswith("/") else None


def load_halt_marker(uri: str | None = None) -> object | None:
    """Fetch the central halt marker, returning ``None`` on every uncertainty."""
    location = _halt_marker_location(uri)
    if location is None:
        return None
    try:
        from .v2_pilot_storage import storage_client
        return storage_client().bucket(location[0]).blob(location[1]).download_as_text()
    except Exception as exc:  # noqa: BLE001 - a missing marker fails closed downstream
        LOGGER.warning("v2_paper_halt_marker_unavailable error_type=%s", type(exc).__name__)
        return None
