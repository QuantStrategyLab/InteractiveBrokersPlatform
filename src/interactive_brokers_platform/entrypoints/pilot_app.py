"""Gunicorn entry point for a single pilot service."""

from functools import partial
import os
import sys
from threading import Lock
from types import SimpleNamespace

from flask import Flask

from ..application import v2_pilot_gateway as gateway
from ..application.v2_pilot_gateway import IBKRGatewayUnavailableError, get_compute_discovery, get_project_id
from ..v2_pilot_profiles import validate_profile_settings
from ..v2_pilot_settings import load_startup_settings, resolve_ib_gateway_ip_mode
from .v2_pilot_routes import register_pilot_routes


def _publish_ib_host(value):
    global IB_HOST
    IB_HOST = value


def _load_settings():
    values, _, _ = load_startup_settings(project_id_resolver=get_project_id)
    return SimpleNamespace(**values)


RUNTIME_SETTINGS = _load_settings()
ACCOUNT_IDS = RUNTIME_SETTINGS.account_ids
SERVICE_NAME = RUNTIME_SETTINGS.service_name
IB_PORT = RUNTIME_SETTINGS.ib_gateway_port
IB_CLIENT_ID = RUNTIME_SETTINGS.ib_client_id
IB_CONNECT_TIMEOUT_SECONDS = gateway.get_ib_connect_timeout_seconds()
IB_HOST = None
STRATEGY_RUN_LOCK = Lock()

validate_profile_settings(RUNTIME_SETTINGS)
gateway._load_limit_buy_premium_by_symbol(*gateway.LIMIT_PREMIUM_ENV)

_service = sys.modules[__name__]
get_ib_gateway_ip_mode = partial(gateway.get_ib_gateway_ip_mode, _service)
resolve_gce_instance_ip = partial(gateway.resolve_gce_instance_ip, _service)
get_ib_host = partial(gateway.get_ib_host, _service)

app = Flask(__name__, static_folder=None)
register_pilot_routes(_service)
