"""Scheduler execution for one deployment-bound PAPER or LIVE account."""

from dataclasses import asdict
from datetime import datetime
from functools import partial
import json
import os
import re
from uuid import uuid4

from flask import request
from quant_platform_kit.ibkr.connection import connect_ib
from quant_platform_kit.markets.sessions import resolve_market_session

from .v2_pilot_live import run_pilot_live
from .v2_pilot_rehearsal import run_pilot_rehearsal
from ..application.v2_paper_execute_route import _utc_now
from ..application.v2_pilot_assembly import build_pilot_runtime
from ..application.v2_pilot_facts import _ET
from ..application.v2_pilot_route_auth import (
    _publish, account_bound, authenticate_scheduler, bound_mode, public_summary, publish_json,
)
from ..application.v2_pilot_signal_inputs import signal_date_for
from ..application.v2_pilot_wiring import PilotWiring, connect_broker, read_gcs_object, require_client_id
from ..application.v2_pilot_wiring_config import PREFIX, load_deployment


def _scheduled_at() -> str | None:
    value = request.headers.get("X-CloudScheduler-ScheduleTime", "")
    timestamp = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:[0-5]\d)"
    if not re.fullmatch(timestamp, value, flags=re.ASCII):
        return None
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return None
    return value


def _receipt_destination(main, operation: str, received_at: datetime, read_object) -> str | None:
    try:
        deployment = load_deployment()
        prefix = deployment.observe_reports if operation == "observe" else deployment.receipts
        artifact = deployment.registration_candidates if operation == "register-capture" else prefix
        if not prefix or not artifact:
            return None
        accounts = (deployment.namespace.account_id, deployment.peer_namespace.account_id, *main.ACCOUNT_IDS)
        if any(account.casefold() in path.casefold() for account in accounts for path in (prefix, artifact)):
            return None
        limits = PilotWiring(deployment, read_object).load_config(received_at).limits
        if deployment.fuse_uri != limits.fuse_source:
            return None
        return prefix
    except Exception:
        return None


def _outcome(body: dict, status: int, operation: str) -> str:
    error = body.get("error", "")
    if error == "already_registered":
        return error
    if error == "execute_outcome_unknown":
        return "unknown"
    if error.endswith("_not_started"):
        return "not_started"
    if error.endswith("_configuration_invalid") or status == 404:
        return "config_invalid"
    if status in (400, 409):
        return "bad_request" if status == 400 else "busy"
    return {
        "skipped": "skipped_not_session", "observed": "completed", "captured": "captured",
        "completed": "registered" if operation == "register-register" else "completed",
        "blocked": "blocked", "unknown": "unknown",
    }.get(body.get("status", ""), "error")


def _finish_call(main, operation: str, received_at: datetime, call: dict, response, destination: str | None):
    body, status = response
    outcome = _outcome(body, status, operation)
    if outcome == "already_registered":
        operation = "register-already"
    call_id = uuid4().hex
    call.update(
        schema_version="pilot-call-receipt.v1", call_id=call_id, received_at=received_at.isoformat(),
        service=main.SERVICE_NAME, operation=operation, scheduled_at=_scheduled_at(),
        http_status=status, outcome=outcome, reasons=body.get("reasons", [body["error"]] if "error" in body else []),
        cycle_receipt_key=call.get("cycle_receipt_key"),
    )
    if destination is not None:
        day = received_at.astimezone(_ET).date()
        try:
            publish_json(f"{destination}calls/{day}/", json.dumps(call), call_id=call_id)
            return response
        except Exception:
            pass
    if status == 200:
        return {"error": "receipt_publish_failed"}, 500
    return response


def handle_pilot_call(main, operation: str, received_at: datetime, read_object, run, *, enabled=None):
    route = operation.partition("-")[0]
    if not authenticate_scheduler():
        return {"error": f"{route}_unauthorized"}, 403
    destination = _receipt_destination(main, operation, received_at, read_object)
    call = {}
    if request.args or request.get_json(silent=True) != {}:
        response = {"error": f"{route}_empty_object_required"}, 400
    elif enabled is not None and not enabled():
        response = {"error": f"{route}_disabled"}, 404
    elif not main.STRATEGY_RUN_LOCK.acquire(blocking=False):
        response = {"error": f"{route}_busy"}, 409
    else:
        try:
            response = run(call)
        finally:
            main.STRATEGY_RUN_LOCK.release()
    return _finish_call(main, operation, received_at, call, response, destination)


def _enabled_mode(main) -> str | None:
    mode = bound_mode(main)
    if mode and os.getenv(PREFIX + mode.upper() + "_ENABLED") == "true":
        return mode
    return None


def _execute(main, mode: str, call: dict):
    try:
        now = _utc_now()
        window, error = resolve_market_session(calendar_name="NYSE", now=now)
        if error is not None:
            return {"error": "execute_not_started"}, 503
        if window is None or not window.is_open_at(now):
            return {"status": "skipped", "reasons": ["NOT_A_SESSION"]}, 200
        signal_date = signal_date_for(now.astimezone(_ET).date())
        deployment = load_deployment()
        release = main.RUNTIME_SETTINGS.runtime_target.strategy_release
        if not deployment.receipts or not account_bound(main, mode, deployment):
            return {"error": "execute_configuration_invalid"}, 503
        require_client_id(main.IB_CLIENT_ID)
        host = main.get_ib_host()
    except Exception as exc:
        call["exception"] = type(exc).__name__
        return {"error": "execute_not_started"}, 503

    # Even a failed handshake can mean the Gateway was reached.
    receipt = None
    try:
        session = connect_broker(
            connect_ib, host=host, port=main.IB_PORT, client_id=main.IB_CLIENT_ID,
            timeout=main.IB_CONNECT_TIMEOUT_SECONDS, readonly=False,
        )
        wiring = PilotWiring(deployment, read_gcs_object, session)
        try:
            runtime = build_pilot_runtime(wiring, now=_utc_now, strategy_release=release)
            run = run_pilot_rehearsal if mode == "paper" else run_pilot_live
            receipt = run(signal_date=signal_date, runtime=runtime)
            call["cycle_receipt_key"] = _publish(deployment.receipts, asdict(receipt))
            summary = public_summary(receipt)
            if receipt.status == "unknown":
                return {**summary, "error": "execute_outcome_unknown"}, 500
            return summary, 200
        finally:
            wiring.broker().disconnect()
    except Exception as exc:
        call["exception"] = type(exc).__name__
        failure = {"error": "execute_outcome_unknown", "reasons": ["PILOT_RECONCILIATION_REQUIRED"]}
        if receipt is not None:
            failure["status"] = receipt.status
        return failure, 500


def register_execute_route(main) -> None:
    mode = _enabled_mode(main)
    if mode is not None:
        @main.app.post("/v2-pilot-" + mode)
        def pilot_execute():
            return handle_pilot_call(
                main, "execute-" + mode, _utc_now(), read_gcs_object, partial(_execute, main, mode),
                enabled=lambda: _enabled_mode(main) == mode,
            )
