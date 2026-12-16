"""Shared Scheduler authentication and create-only pilot report storage."""

from datetime import date
import json
import os
from uuid import uuid4

from flask import request
from google.auth.transport.requests import Request
from google.cloud import storage
from google.oauth2 import id_token

from .v2_paper_execute_route import PAPER_PORTS
from .v2_pilot_wiring_config import PREFIX


def paper_service_bound(main) -> bool:
    return (
        os.getenv(PREFIX + "SERVICE_NAME") == main.SERVICE_NAME == "pilot-paper"
        and os.getenv("K_SERVICE", main.SERVICE_NAME) == "pilot-paper"
        and main.RUNTIME_SETTINGS.ib_gateway_mode == "paper"
        and main.RUNTIME_SETTINGS.runtime_target is not None
        and main.RUNTIME_SETTINGS.runtime_target.execution_environment in ("paper", "dry_run")
        and main.IB_PORT in PAPER_PORTS
    )


def authenticate_scheduler() -> bool:
    audience = os.getenv(PREFIX + "OIDC_AUDIENCE")
    subjects = {s.strip() for s in os.getenv(PREFIX + "CALLER_SUBJECTS", "").split(",") if s.strip()}
    header = request.headers.get("Authorization", "")
    if not audience or audience != audience.strip() or not subjects or not header.startswith("Bearer "):
        return False
    try:
        claims = id_token.verify_oauth2_token(header[7:], Request(), audience=audience)
        return (claims.get("iss") in {"accounts.google.com", "https://accounts.google.com"}
                and claims.get("sub") in subjects)
    except Exception:
        return False


def _publish(prefix: str, report: dict) -> None:
    bucket, _, path = prefix.removeprefix("gs://").partition("/")
    blob = storage.Client().bucket(bucket).blob(path + uuid4().hex + ".json")
    payload = json.dumps(report, allow_nan=False, default=_iso_date)
    blob.upload_from_string(payload, content_type="application/json", if_generation_match=0)


def _iso_date(value: object) -> str:
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError("unsupported pilot report value")
