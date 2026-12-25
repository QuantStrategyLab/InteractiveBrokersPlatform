"""Authenticated Scheduler entry for one physical PAPER account."""

from __future__ import annotations

import os
from uuid import uuid4

from flask import request
from quant_platform_kit.ibkr.connection import connect_ib

from .v2_pilot_execute_route import finish_call
from .v2_pilot_observe import blocked_report, run_pilot_observe
from ..application.v2_paper_execute_route import _utc_now
from ..application.v2_pilot_assembly import build_registration_runtime
from ..application.v2_pilot_registration import pending_renewal, register
from ..application.v2_pilot_observe import build_observe_runtime
from ..application.v2_pilot_route_auth import _publish, authenticate_scheduler, log_failure, paper_service_bound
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
        if pending_renewal(runtime.config.limits.cap_record, deployment.namespace.capital_state):
            renewal = build_registration_runtime(
                wiring, now=_utc_now, strategy_release=main.RUNTIME_SETTINGS.runtime_target.strategy_release,
            )
            receipt = register(renewal, renewal_only=True)
            if receipt.status != "completed":
                return blocked_report(list(receipt.reasons), runtime)
        return run_pilot_observe(runtime)
    finally:
        ib.disconnect()


def handle_observe(main):
    received_at, call_id = _utc_now(), uuid4().hex
    if not _enabled(main):
        return {"error": "observe_disabled"}, 404
    if not authenticate_scheduler():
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
        key = _publish(deployment.observe_reports, report)
    except PilotWiringError as exc:
        log_failure("observe", exc)
        if exc.reason in {"fuse_binding_mismatch", "lease_binding_mismatch", "namespace_overlap", "legacy_namespace_overlap"}:
            return blocked_report([exc.reason]), 503
        return {"error": "observe_read_or_publish_failed"}, 503
    except Exception as exc:
        log_failure("observe", exc)
        return {"error": "observe_read_or_publish_failed"}, 503
    finally:
        main.STRATEGY_RUN_LOCK.release()
    call = {"call_id": call_id, "artifact": ("observe", deployment.observe_reports, key)}
    return finish_call(main, received_at, (report, 200), call)


def register_observe_route(main) -> None:
    if _enabled(main):
        @main.app.post("/v2-pilot-observe")
        def pilot_observe():
            return handle_observe(main)
