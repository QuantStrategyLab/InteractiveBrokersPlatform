"""Owner-triggered Scheduler entry for pilot cumulative loss recovery."""

from dataclasses import asdict
from functools import partial
import os
from uuid import uuid4

from quant_platform_kit.ibkr.connection import connect_ib
from quant_platform_kit.markets.sessions import resolve_market_session

from .v2_pilot_execute_route import finish_call
from ..application.v2_paper_execute_route import _utc_now
from ..application.v2_pilot_assembly import build_registration_runtime
from ..application.v2_pilot_reauthorization import reauthorize
from ..application.v2_pilot_route_auth import _publish, account_bound, bound_mode, handle_bound_request, public_summary
from ..application.v2_pilot_wiring import PilotWiring, connect_broker, read_gcs_object, require_client_id
from ..application.v2_pilot_wiring_config import PREFIX, load_deployment


def _enabled_mode(main) -> str | None:
    if os.getenv(PREFIX + "REAUTHORIZE_ENABLED") == "true":
        return bound_mode(main)
    return None


def _reauthorize(main, mode: str, call: dict):
    try:
        deployment = load_deployment()
        if not account_bound(main, mode, deployment) or not deployment.receipts:
            return {"error": "reauthorize_configuration_invalid"}, 503
        require_client_id(main.IB_CLIENT_ID)
        now = _utc_now()
        window, error = resolve_market_session(calendar_name="NYSE", now=now)
        if error is not None:
            return {"error": "reauthorize_not_started"}, 503
        if window is None or not window.is_open_at(now):
            return {"status": "skipped", "reasons": ["NOT_A_SESSION"]}, 200
        session = connect_broker(
            connect_ib, host=main.get_ib_host(), port=main.IB_PORT, client_id=main.IB_CLIENT_ID,
            timeout=main.IB_CONNECT_TIMEOUT_SECONDS, readonly=True,
        )
        wiring = PilotWiring(deployment, read_gcs_object, session)
        try:
            runtime = build_registration_runtime(
                wiring, now=_utc_now, strategy_release=main.RUNTIME_SETTINGS.runtime_target.strategy_release,
            )
            receipt = reauthorize(runtime, call_id=call["call_id"])
            key = _publish(deployment.receipts, asdict(receipt))
            call["artifact"] = ("reauthorize", deployment.receipts, key)
            return public_summary(receipt), 200
        finally:
            wiring.broker().disconnect()
    except Exception as exc:
        call["exception"] = type(exc).__name__
        return {"error": "reauthorize_failed"}, 503


def register_reauthorize_route(main) -> None:
    mode = _enabled_mode(main)
    if mode is not None:
        @main.app.post("/v2-pilot-reauthorize")
        def pilot_reauthorize():
            received_at, call = _utc_now(), {"call_id": uuid4().hex}
            response = handle_bound_request(main, mode, "reauthorize", _enabled_mode, partial(_reauthorize, call=call))
            return finish_call(main, received_at, response, call)
