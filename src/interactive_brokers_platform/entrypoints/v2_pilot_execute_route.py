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
    _publish, account_bound, bound_mode, handle_bound_request, public_summary, publish_json,
)
from ..application.v2_pilot_signal_inputs import signal_date_for
from ..application.v2_pilot_storage import storage_scope
from ..application.v2_pilot_wiring import PilotWiring, connect_broker, read_gcs_object, require_client_id
from ..application.v2_pilot_wiring_config import PREFIX, load_deployment, valid_permit_uri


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


def finish_call(main, received_at: datetime, response, call: dict):
    # Cleanup can change the HTTP response after the artifact was published.
    if "artifact" not in call:
        return response
    operation, prefix, key = call["artifact"]
    body, status = response
    outcome = body.get("status", "error")
    if body.get("error") == "execute_outcome_unknown":
        outcome = "unknown"
    elif outcome == "observed":
        outcome = "completed"
    elif operation == "register-register" and outcome == "completed":
        outcome = "registered"
    call_id = call["call_id"]
    receipt = dict(
        schema_version="pilot-call-receipt.v1", call_id=call_id, received_at=received_at.isoformat(),
        service=main.SERVICE_NAME, operation=operation, scheduled_at=_scheduled_at(),
        http_status=status, outcome=outcome, reasons=body.get("reasons", [body["error"]] if "error" in body else []),
        cycle_receipt_key=key,
    )
    if "settle_only" in call:
        receipt["settle_only"] = call["settle_only"]
    if "exception" in call:
        receipt["exception"] = call["exception"]
    day = received_at.astimezone(_ET).date()
    try:
        publish_json(f"{prefix}calls/{day}/", json.dumps(receipt), call_id=call_id)
    except Exception:
        if status == 200:
            return {"error": "receipt_publish_failed"}, 500
    return response


def _enabled_mode(main) -> str | None:
    mode = bound_mode(main)
    if mode == "live" and not valid_permit_uri(os.getenv(PREFIX + "STOP_OBJECT")):
        return None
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
    except Exception:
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
            receipt = run(signal_date=signal_date, runtime=runtime, call_id=call["call_id"])
            key = _publish(deployment.receipts, asdict(receipt))
            call["artifact"] = ("execute-" + mode, deployment.receipts, key)
            summary = public_summary(receipt)
            decision = receipt.evidence and receipt.evidence.decision
            if decision and decision.settle_only:
                summary["settle_only"] = call["settle_only"] = decision.settle_only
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
        @storage_scope()
        def pilot_execute():
            received_at, call = _utc_now(), {"call_id": uuid4().hex}
            response = handle_bound_request(main, mode, "execute", _enabled_mode, partial(_execute, call=call))
            return finish_call(main, received_at, response, call)
