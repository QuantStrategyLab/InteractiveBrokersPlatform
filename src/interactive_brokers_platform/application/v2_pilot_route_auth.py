"""Route-specific pilot authentication and create-only pilot report storage."""

from datetime import date
import json
import logging
import os
from pathlib import PurePath
import traceback
from typing import Any
from uuid import uuid4

from flask import request
from google.auth.transport.requests import Request
from google.cloud import storage
from google.oauth2 import id_token
from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError

from .v2_paper_execute_route import PAPER_PORTS
from .v2_pilot_rehearsal import PilotCycleReceipt, public_reason
from .v2_pilot_storage import storage_client
from .v2_pilot_wiring_config import PREFIX, PilotDeployment, PilotWiringError, caller_subjects


def paper_service_bound(main) -> bool:
    return (
        os.getenv(PREFIX + "SERVICE_NAME") == main.SERVICE_NAME == "pilot-paper"
        and os.getenv("K_SERVICE", main.SERVICE_NAME) == "pilot-paper"
        and main.RUNTIME_SETTINGS.ib_gateway_mode == "paper"
        and main.RUNTIME_SETTINGS.runtime_target is not None
        and main.RUNTIME_SETTINGS.runtime_target.execution_environment in ("paper", "dry_run")
        and main.IB_PORT in PAPER_PORTS
    )


def bound_mode(main) -> str | None:
    if paper_service_bound(main):
        return "paper"
    if (
        os.getenv(PREFIX + "SERVICE_NAME") == main.SERVICE_NAME == os.getenv("K_SERVICE") == "pilot-live"
        and main.RUNTIME_SETTINGS.ib_gateway_mode == "live"
        and main.RUNTIME_SETTINGS.runtime_target is not None
        and main.RUNTIME_SETTINGS.runtime_target.execution_environment == "live"
        and main.IB_PORT not in PAPER_PORTS
    ):
        return "live"
    return None


def account_bound(main, mode: str, deployment: PilotDeployment) -> bool:
    return (deployment.mode == mode and bool(main.RUNTIME_SETTINGS.runtime_target.strategy_release)
            and tuple(main.ACCOUNT_IDS) == (deployment.namespace.account_id,))


def authenticate_scheduler() -> bool:
    return _authenticate("execute")


def _authenticate(operation: str) -> bool:
    audience = os.getenv(PREFIX + "OIDC_AUDIENCE")
    try:
        scheduler, ops, status = caller_subjects(os.environ)
    except PilotWiringError:
        return False
    subjects = {"execute": scheduler, "register": ops, "reauthorize": ops, "status": status}.get(operation)
    header = request.headers.get("Authorization", "")
    if not audience or audience != audience.strip() or not subjects or not header.startswith("Bearer "):
        return False
    try:
        claims = id_token.verify_oauth2_token(header[7:], Request(), audience=audience)
        return (claims.get("iss") in {"accounts.google.com", "https://accounts.google.com"}
                and claims.get("sub") in subjects)
    except Exception:
        return False


def handle_bound_request(main, mode: str, operation: str, enabled_mode, run):
    if not _authenticate(operation):
        return {"error": f"{operation}_unauthorized"}, 403
    if request.args or request.get_json(silent=True) != {}:
        return {"error": f"{operation}_empty_object_required"}, 400
    if enabled_mode(main) != mode:
        return {"error": f"{operation}_disabled"}, 404
    if not main.STRATEGY_RUN_LOCK.acquire(blocking=False):
        return {"error": f"{operation}_busy"}, 409
    try:
        return run(main, mode)
    finally:
        main.STRATEGY_RUN_LOCK.release()


def log_failure(operation: str, exc: Exception) -> None:
    """Record why a route refused. Exception text can hold accounts or resource names, so leave it out."""
    reason = exc.reason if isinstance(exc, PilotWiringError) else ""
    if isinstance(exc, PilotLimitError):
        reason = exc.code
    frame = traceback.extract_tb(exc.__traceback__)[-1]
    logging.getLogger(__name__).error(
        "pilot_%s_failed error=%s reason=%s at=%s:%s",
        operation, type(exc).__name__, reason or "none", PurePath(frame.filename).name, frame.lineno,
    )


def public_summary(receipt: PilotCycleReceipt) -> dict:
    return {
        "status": receipt.status, "reasons": [public_reason(reason) for reason in receipt.reasons],
        "signal_date": receipt.signal_date.isoformat(),
        "risk_tier": receipt.risk_tier,
    }


def _publish(prefix: str, report: dict) -> str:
    return publish_json(prefix, json.dumps(report, allow_nan=False, default=_iso_date))


def publish_json(prefix: str, payload: str | bytes, *, call_id: str | None = None) -> str:
    bucket, _, path = prefix.removeprefix("gs://").partition("/")
    key = path + (call_id or uuid4().hex) + ".json"
    blob = storage_client(factory=storage.Client).bucket(bucket).blob(key)
    options: dict[str, Any] = {"retry": None} if call_id is not None else {}
    blob.upload_from_string(payload, content_type="application/json", if_generation_match=0, **options)
    return key


def _iso_date(value: object) -> str:
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError("unsupported pilot report value")
