"""Collect one ops snapshot and publish it after releasing the strategy lock."""

import json
import os
from uuid import uuid4

from flask import Response

from ..application.v2_paper_execute_route import _utc_now
from ..application.v2_pilot_facts import _ET
from ..application.v2_pilot_ops_status import read_status
from ..application.v2_pilot_route_auth import account_bound, bound_mode, handle_bound_request, publish_json
from ..application.v2_pilot_wiring_config import PREFIX, PilotWiringError, load_deployment


def _enabled_mode(main) -> str | None:
    if os.getenv(PREFIX + "STATUS_ENABLED") == "true":
        return bound_mode(main)
    return None


def _read(main, mode: str):
    try:
        deployment = load_deployment()
    except PilotWiringError:
        return {"error": "status_configuration_invalid"}, 503
    if not deployment.receipts or not account_bound(main, mode, deployment):
        return {"error": "status_configuration_invalid"}, 503
    day = _utc_now().astimezone(_ET).date().isoformat()
    fields = read_status(main, deployment)
    snapshot = dict(snapshot_id=uuid4().hex, environment=mode, trade_date=day, fields=fields)
    return (deployment.receipts, snapshot), 200


def _publish_snapshot(prefix: str, snapshot: dict):
    try:
        payload = json.dumps(snapshot, allow_nan=False)
        publish_json(f"{prefix}status/{snapshot['trade_date']}/", payload, call_id=snapshot["snapshot_id"])
    except Exception:
        return {"error": "status_publish_failed"}, 500
    return Response(payload, mimetype="application/json")


def register_status_route(main) -> None:
    mode = _enabled_mode(main)
    if mode is not None:
        @main.app.post("/v2-pilot-status")
        def pilot_status():
            result, status = handle_bound_request(main, mode, "status", _enabled_mode, _read)
            if isinstance(result, dict):
                return result, status
            return _publish_snapshot(*result)
