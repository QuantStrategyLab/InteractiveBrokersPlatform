"""Scheduler execution for one deployment-bound PAPER or LIVE account."""

from dataclasses import asdict
import os
import re

from flask import request
from quant_platform_kit.ibkr.connection import connect_ib
from quant_platform_kit.markets.sessions import resolve_market_session

from .v2_pilot_live import run_pilot_live
from .v2_pilot_rehearsal import run_pilot_rehearsal
from ..application.v2_paper_execute_route import PAPER_PORTS, _utc_now
from ..application.v2_pilot_assembly import build_pilot_runtime
from ..application.v2_pilot_facts import _ET
from ..application.v2_pilot_rehearsal import PilotCycleReceipt
from ..application.v2_pilot_route_auth import _publish, authenticate_scheduler, paper_service_bound
from ..application.v2_pilot_signal_inputs import signal_date_for
from ..application.v2_pilot_wiring import PilotWiring, connect_broker, read_gcs_object, require_client_id
from ..application.v2_pilot_wiring_config import PREFIX, load_deployment


def _enabled_mode(main) -> str | None:
    if os.getenv(PREFIX + "PAPER_ENABLED") == "true" and paper_service_bound(main):
        return "paper"
    if (
        os.getenv(PREFIX + "LIVE_ENABLED") == "true"
        and os.getenv(PREFIX + "SERVICE_NAME") == main.SERVICE_NAME == os.getenv("K_SERVICE") == "pilot-live"
        and main.RUNTIME_SETTINGS.ib_gateway_mode == "live"
        and main.RUNTIME_SETTINGS.runtime_target is not None
        and main.RUNTIME_SETTINGS.runtime_target.execution_environment == "live"
        and main.IB_PORT not in PAPER_PORTS
    ):
        return "live"
    return None


def _public_reason(reason: str) -> str:
    code = reason.partition(":")[0]
    return code if re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code) else "PILOT_REASON_REDACTED"


def _summary(receipt: PilotCycleReceipt) -> dict:
    return {
        "status": receipt.status, "reasons": [_public_reason(reason) for reason in receipt.reasons],
        "signal_date": receipt.signal_date.isoformat(),
        "risk_tier": receipt.risk_tier,
    }


def _execute(main, mode: str):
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
        if (deployment.mode != mode or not deployment.receipts or not release
                or tuple(main.ACCOUNT_IDS) != (deployment.namespace.account_id,)):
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
            receipt = run(signal_date=signal_date, runtime=runtime)
            _publish(deployment.receipts, asdict(receipt))
            summary = _summary(receipt)
            if receipt.status == "unknown":
                return {**summary, "error": "execute_outcome_unknown"}, 500
            return summary, 200
        finally:
            wiring.broker().disconnect()
    except Exception:
        failure = {"error": "execute_outcome_unknown", "reasons": ["PILOT_RECONCILIATION_REQUIRED"]}
        if receipt is not None:
            failure["status"] = receipt.status
        return failure, 500


def handle_execute(main, mode: str):
    if not authenticate_scheduler():
        return {"error": "execute_unauthorized"}, 403
    if request.args or request.get_json(silent=True) != {}:
        return {"error": "execute_empty_object_required"}, 400
    if _enabled_mode(main) != mode:
        return {"error": "execute_disabled"}, 404
    if not main.STRATEGY_RUN_LOCK.acquire(blocking=False):
        return {"error": "execute_busy"}, 409
    try:
        return _execute(main, mode)
    finally:
        main.STRATEGY_RUN_LOCK.release()


def register_execute_route(main) -> None:
    mode = _enabled_mode(main)
    if mode is not None:
        @main.app.post("/v2-pilot-" + mode)
        def pilot_execute():
            return handle_execute(main, mode)
