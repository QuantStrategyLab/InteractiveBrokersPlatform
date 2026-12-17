"""Scheduler execution for one deployment-bound PAPER or LIVE account."""

from dataclasses import asdict
import os

from quant_platform_kit.ibkr.connection import connect_ib
from quant_platform_kit.markets.sessions import resolve_market_session

from .v2_pilot_live import run_pilot_live
from .v2_pilot_rehearsal import run_pilot_rehearsal
from ..application.v2_paper_execute_route import _utc_now
from ..application.v2_pilot_assembly import build_pilot_runtime
from ..application.v2_pilot_facts import _ET
from ..application.v2_pilot_route_auth import _publish, account_bound, bound_mode, handle_bound_request, public_summary
from ..application.v2_pilot_signal_inputs import signal_date_for
from ..application.v2_pilot_wiring import PilotWiring, connect_broker, read_gcs_object, require_client_id
from ..application.v2_pilot_wiring_config import PREFIX, load_deployment


def _enabled_mode(main) -> str | None:
    mode = bound_mode(main)
    if mode and os.getenv(PREFIX + mode.upper() + "_ENABLED") == "true":
        return mode
    return None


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
            receipt = run(signal_date=signal_date, runtime=runtime)
            _publish(deployment.receipts, asdict(receipt))
            summary = public_summary(receipt)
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


def register_execute_route(main) -> None:
    mode = _enabled_mode(main)
    if mode is not None:
        @main.app.post("/v2-pilot-" + mode)
        def pilot_execute():
            return handle_bound_request(main, mode, "execute", _enabled_mode, _execute)
