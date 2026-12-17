"""Authenticated Scheduler entry for one physical PAPER account."""

from __future__ import annotations

import json
import os
from uuid import uuid4

from flask import request
from google.auth.transport.requests import Request
from google.cloud import storage
from google.oauth2 import id_token
from quant_platform_kit.ibkr.connection import connect_ib

from .v2_pilot_observe import run_pilot_observe
from ..application.v2_paper_execute_route import PAPER_PORTS, _utc_now
from ..application.v2_pilot_observe import build_observe_runtime
from ..application.v2_pilot_wiring import PilotWiring, connect_broker, read_gcs_object, require_client_id
from ..application.v2_pilot_wiring_config import PREFIX, PilotWiringError, load_deployment


def _enabled(main) -> bool:
    return (
        os.getenv(PREFIX + "OBSERVE_ENABLED") == "true"
        and os.getenv(PREFIX + "SERVICE_NAME") == main.SERVICE_NAME == "pilot-paper"
        and os.getenv("K_SERVICE", main.SERVICE_NAME) == "pilot-paper"
        and main.RUNTIME_SETTINGS.ib_gateway_mode == "paper"
        and main.RUNTIME_SETTINGS.runtime_target is not None
        and main.RUNTIME_SETTINGS.runtime_target.execution_environment in ("paper", "dry_run")
        and main.IB_PORT in PAPER_PORTS
    )


def authenticate_observe() -> bool:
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
    blob.upload_from_string(json.dumps(report, allow_nan=False), content_type="application/json", if_generation_match=0)


def _observe(main, deployment):
    require_client_id(main.IB_CLIENT_ID)
    session = connect_broker(
        connect_ib, host=main.get_ib_host(), port=main.IB_PORT, client_id=main.IB_CLIENT_ID,
        timeout=main.IB_CONNECT_TIMEOUT_SECONDS, readonly=True,
    )
    wiring = PilotWiring(deployment, read_gcs_object, session)
    ib = wiring.broker()
    try:
        runtime = build_observe_runtime(wiring, now=_utc_now, environ=os.environ)
        return run_pilot_observe(runtime)
    finally:
        ib.disconnect()


def handle_observe(main):
    if not _enabled(main):
        return {"error": "observe_disabled"}, 404
    if not authenticate_observe():
        return {"error": "observe_unauthorized"}, 403
    if request.args or request.get_json(silent=True) != {}:
        return {"error": "observe_empty_object_required"}, 400
    if not main.STRATEGY_RUN_LOCK.acquire(blocking=False):
        return {"error": "observe_busy"}, 409
    try:
        deployment = load_deployment()
        if not deployment.observe_reports or tuple(main.ACCOUNT_IDS) != (deployment.namespace.account_id,):
            return {"error": "observe_configuration_invalid"}, 503
        report = _observe(main, deployment)
        _publish(deployment.observe_reports, report)
        return report, 200
    except PilotWiringError as exc:
        if exc.reason in {"fuse_binding_mismatch", "lease_binding_mismatch", "namespace_overlap", "legacy_namespace_overlap"}:
            return {"status": "blocked", "reasons": [exc.reason], "roll": None, "plan": None}, 503
        return {"error": "observe_read_or_publish_failed"}, 503
    except Exception:
        return {"error": "observe_read_or_publish_failed"}, 503
    finally:
        main.STRATEGY_RUN_LOCK.release()


def register_observe_route(main) -> None:
    if _enabled(main):
        @main.app.post("/v2-pilot-observe")
        def pilot_observe():
            return handle_observe(main)
