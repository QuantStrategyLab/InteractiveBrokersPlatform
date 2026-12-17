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
from ..application.v2_pilot_wiring import PilotWiring, connect_broker, read_gcs_object, require_client_id
from ..application.v2_pilot_wiring_config import (
    LEGACY_PAPER_URIS, PREFIX, SERVICE_MODES, PilotWiringError, _ACCOUNT, _output_prefix, _overlap,
    _peer, _read, _resources, load_deployment,
)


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


def _call_prefix(main, suffix: str, cycle_key: str | None) -> str:
    # Early refusals cannot depend on a valid deployment. Check the destination
    # against both accounts and the other protected objects independently.
    prefix = _output_prefix(os.environ, suffix)
    mode = SERVICE_MODES[main.SERVICE_NAME]
    peer = _peer(os.environ[PREFIX + "PEER_NAMESPACE_JSON"], mode)
    account = _read(os.environ, "ACCOUNT_ID", _ACCOUNT[mode])
    accounts = (account, peer.account_id, *main.ACCOUNT_IDS)
    if any(identifier in prefix or identifier in (cycle_key or "") for identifier in accounts):
        raise PilotWiringError("account_in_receipt_key")
    protected = [value for name, value in os.environ.items()
                 if name != PREFIX + suffix and (name.startswith(PREFIX) or name in LEGACY_PAPER_URIS)]
    protected.extend(_resources(peer))
    protected.extend((
        os.getenv(PREFIX + "CAPITAL_STATE", "") + ".initialized",
        os.getenv("IBKR_V2_PAPER_STATE_GCS_URI", "") + ".scaling.json",
    ))
    if any(_overlap(prefix, other) for other in protected):
        raise PilotWiringError("namespace_overlap")
    return prefix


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


def record_exception(call: dict, exc: Exception) -> None:
    call["exception"] = type(exc).__name__
    if isinstance(exc, PilotWiringError) and exc.reason in {
        "namespace_overlap", "legacy_namespace_overlap", "fuse_binding_mismatch",
        "lease_binding_mismatch", "account_in_receipt_key",
    }:
        call["isolation_refused"] = True


def finish_call(main, operation: str, received_at: datetime, call: dict, response):
    body, status = response
    if status == 403 or call.get("isolation_refused"):
        return response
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
    try:
        suffix = "OBSERVE_REPORTS" if operation == "observe" else "RECEIPTS"
        prefix = _call_prefix(main, suffix, call["cycle_receipt_key"])
        day = received_at.astimezone(_ET).date()
        publish_json(f"{prefix}calls/{day}/", json.dumps(call), call_id=call_id)
    except Exception:
        if status == 200:
            return {"error": "receipt_publish_failed"}, 500
    return response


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
        record_exception(call, exc)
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
        record_exception(call, exc)
        failure = {"error": "execute_outcome_unknown", "reasons": ["PILOT_RECONCILIATION_REQUIRED"]}
        if receipt is not None:
            failure["status"] = receipt.status
        return failure, 500


def register_execute_route(main) -> None:
    mode = _enabled_mode(main)
    if mode is not None:
        @main.app.post("/v2-pilot-" + mode)
        def pilot_execute():
            received_at, call = _utc_now(), {}
            response = handle_bound_request(main, mode, "execute", _enabled_mode, partial(_execute, call=call))
            return finish_call(main, "execute-" + mode, received_at, call, response)
