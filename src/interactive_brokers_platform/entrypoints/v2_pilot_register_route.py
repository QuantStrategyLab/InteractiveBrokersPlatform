"""Owner-triggered ops entry for pilot registration and renewal."""

from dataclasses import asdict
from datetime import date
from functools import partial
from hashlib import sha256
import os
from uuid import uuid4

from quant_platform_kit.ibkr.connection import connect_ib
from quant_platform_kit.common.pilot_reservations import _parse
from quant_platform_kit.common.jsonio import strict_json_loads
from quant_platform_kit.markets.sessions import resolve_market_session

from .v2_pilot_execute_route import finish_call
from ..application.v2_pilot_probes import _utc_now
from ..application.v2_pilot_assembly import build_registration_runtime
from ..application.v2_pilot_baseline import BaselineState, encode, initialized
from ..application.v2_pilot_facts import _ET
from ..application.v2_pilot_registration import capture, pending_renewal, register
from ..application.v2_pilot_route_auth import (
    _publish, account_bound, bound_mode, handle_bound_request, log_failure, public_summary, publish_json,
)
from ..application.v2_pilot_run_lease import PilotStore, _manager
from ..application.v2_pilot_runtime import PilotRuntime
from ..application.v2_pilot_signal_state import SignalState, fresh_start
from ..application.v2_pilot_wiring import PilotWiring, connect_broker, read_gcs_object, require_client_id
from ..application.v2_pilot_wiring_config import PREFIX, REGISTRATION, PilotWiringError, load_deployment


def _enabled_mode(main) -> str | None:
    if os.getenv(PREFIX + "REGISTER_ENABLED") == "true" or os.getenv(PREFIX + "SUCCESSOR_SHA256"):
        return bound_mode(main)
    return None


def _capture(runtime: PilotRuntime, day: date, prefix: str, call: dict):
    manager = _manager(runtime, "capture")
    lease = manager.acquire("capture")
    try:
        manager.assert_held(lease)
        initial = fresh_start(day, runtime.approved().limits)
        payload = capture(runtime, initial).encode("utf-8")
        call["artifact"] = ("register-capture", prefix, publish_json(prefix, payload))
        return {"status": "captured", "digest": sha256(payload).hexdigest()}, 200
    finally:
        manager.release(lease)


def _run(main, deployment, day: date, call: dict, renewing: bool):
    capturing = deployment.registration_sha256 is None
    session = connect_broker(
        connect_ib, host=main.get_ib_host(), port=main.IB_PORT, client_id=main.IB_CLIENT_ID,
        timeout=main.IB_CONNECT_TIMEOUT_SECONDS, readonly=True,
    )
    wiring = PilotWiring(deployment, read_gcs_object, session)
    try:
        runtime = build_registration_runtime(
            wiring, now=_utc_now, strategy_release=main.RUNTIME_SETTINGS.runtime_target.strategy_release,
        )
        if capturing:
            return _capture(runtime, day, deployment.registration_candidates, call)
        receipt = register(runtime, call_id=call["call_id"], renewal_only=renewing)
        key = _publish(deployment.receipts, asdict(receipt))
        call["artifact"] = ("register-register", deployment.receipts, key)
        return public_summary(receipt), 200
    finally:
        wiring.broker().disconnect()


def _can_resume(wiring, text):
    # The registration path repeats these checks under the lease before writing.
    deployment = wiring.deployment
    digest = deployment.registration_sha256
    try:
        saved = BaselineState.parse(text)
        if saved.registration_sha256 != digest or saved.staged:
            return False
        data = strict_json_loads(wiring.read_document(REGISTRATION))
        signal, _ = PilotStore(deployment.namespace.signal_state).load()
        return (all(data.get(k) == v for k, v in encode(saved.baseline).items())
                and data["max_observation_gap_seconds"] == saved.max_observation_gap.total_seconds()
                and signal in (None, SignalState.decode(data["initial_signal"]).dump(digest)))
    except (KeyError, ValueError, TypeError, PilotWiringError):
        return False


def _registration(main, mode: str, call: dict):
    try:
        deployment = load_deployment()
        if not account_bound(main, mode, deployment):
            return {"error": "register_configuration_invalid"}, 503
        require_client_id(main.IB_CLIENT_ID)
        now = _utc_now()
        ns = deployment.namespace
        baseline, _ = PilotStore(ns.baseline_state).load()
        enabled = os.getenv(PREFIX + "REGISTER_ENABLED") == "true"
        day = now.astimezone(_ET).date()
        if baseline is not None:
            wiring = PilotWiring(deployment, read_gcs_object)
            if not deployment.registration_sha256:
                return {"error": "already_registered"}, 409
            if initialized(ns.capital_state):
                config = wiring.load_config(now)
                renewing = pending_renewal(config.limits.cap_record, ns.capital_state)
                if renewing:
                    if not deployment.receipts:
                        return {"error": "register_configuration_invalid"}, 503
                    return _run(main, deployment, day, call, True)
                if not _parse(PilotStore(ns.capital_state).load()[0]).init_incomplete:
                    return {"error": "already_registered"}, 409
            if not enabled or not _can_resume(wiring, baseline):
                return {"error": "already_registered"}, 409
        elif not enabled:
            return {"error": "already_registered"}, 409
        window, error = resolve_market_session(calendar_name="NYSE", now=now)
        if error is not None:
            return {"error": "register_not_started"}, 503
        if window is None or not window.is_open_at(now):
            return {"status": "skipped", "reasons": ["NOT_A_SESSION"]}, 200
        return _run(main, deployment, day, call, False)
    except Exception as exc:
        call["exception"] = type(exc).__name__
        log_failure("register", exc)
        return {"error": "registration_failed"}, 503


def register_registration_route(main) -> None:
    mode = _enabled_mode(main)
    if mode is not None:
        @main.app.post("/v2-pilot-register")
        def pilot_register():
            received_at, call = _utc_now(), {"call_id": uuid4().hex}
            response = handle_bound_request(main, mode, "register", _enabled_mode, partial(_registration, call=call))
            return finish_call(main, received_at, response, call)
