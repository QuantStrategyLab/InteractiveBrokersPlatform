"""Authenticated Scheduler entry for one physical PAPER account."""

from __future__ import annotations

import os

from flask import request
from quant_platform_kit.ibkr.connection import connect_ib

from .v2_pilot_execute_route import finish_call, record_exception
from .v2_pilot_observe import run_pilot_observe
from ..application.v2_paper_execute_route import _utc_now
from ..application.v2_pilot_observe import build_observe_runtime
from ..application.v2_pilot_route_auth import _publish, authenticate_scheduler, paper_service_bound
from ..application.v2_pilot_wiring import PilotWiring, connect_broker, read_gcs_object, require_client_id
from ..application.v2_pilot_wiring_config import PREFIX, PilotWiringError, load_deployment


def _enabled(main) -> bool:
    return os.getenv(PREFIX + "OBSERVE_ENABLED") == "true" and paper_service_bound(main)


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
    received_at = _utc_now()
    if not authenticate_scheduler():
        return {"error": "observe_unauthorized"}, 403
    call = {}
    response = _observe_request(main, call)
    return finish_call(main, "observe", received_at, call, response)


def _observe_request(main, call: dict):
    if request.args or request.get_json(silent=True) != {}:
        return {"error": "observe_empty_object_required"}, 400
    if not main.STRATEGY_RUN_LOCK.acquire(blocking=False):
        return {"error": "observe_busy"}, 409
    try:
        deployment = load_deployment()
        if not deployment.observe_reports or tuple(main.ACCOUNT_IDS) != (deployment.namespace.account_id,):
            return {"error": "observe_configuration_invalid"}, 503
        report = _observe(main, deployment)
        call["cycle_receipt_key"] = _publish(deployment.observe_reports, report)
        return report, 200
    except PilotWiringError as exc:
        record_exception(call, exc)
        if exc.reason in {"fuse_binding_mismatch", "lease_binding_mismatch", "namespace_overlap", "legacy_namespace_overlap"}:
            return {"status": "blocked", "reasons": [exc.reason], "roll": None, "plan": None}, 503
        return {"error": "observe_read_or_publish_failed"}, 503
    except Exception as exc:
        call["exception"] = type(exc).__name__
        return {"error": "observe_read_or_publish_failed"}, 503
    finally:
        main.STRATEGY_RUN_LOCK.release()


def register_observe_route(main) -> None:
    if _enabled(main):
        @main.app.post("/v2-pilot-observe")
        def pilot_observe():
            return handle_observe(main)
