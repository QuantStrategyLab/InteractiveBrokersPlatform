"""Offline parity and isolation of the dedicated pilot Gunicorn entry point."""

import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest

from interactive_brokers_platform.application import v2_pilot_route_auth as auth
from interactive_brokers_platform.application.v2_pilot_wiring_config import PREFIX, PilotWiringError
from tests.test_v2_pilot_execute_route import _settings
from tests.test_v2_pilot_observe_route import CLAIMS, HEADERS

ENTRY = "interactive_brokers_platform.entrypoints.pilot_app"


def _environment(mode):
    return _settings(mode) | {
        "ACCOUNT_GROUP": "default",
        "GOOGLE_CLOUD_PROJECT": "synthetic",
        PREFIX + "OBSERVE_ENABLED": "true",
        PREFIX + "REGISTER_ENABLED": "true",
        PREFIX + "REAUTHORIZE_ENABLED": "true",
        PREFIX + "STATUS_ENABLED": "true",
        PREFIX + "STATUS_SUBJECTS": "reader",
    }


def _pilot(monkeypatch):
    monkeypatch.delitem(sys.modules, ENTRY, raising=False)
    return importlib.import_module(ENTRY)


def _routes(module):
    return {r.rule: r.methods for r in module.app.url_map.iter_rules()}


def _configuration(module):
    target = module.RUNTIME_SETTINGS.runtime_target
    return (
        module.ACCOUNT_IDS, module.SERVICE_NAME, module.IB_CLIENT_ID, module.IB_PORT,
        module.IB_CONNECT_TIMEOUT_SECONDS, module.get_ib_host(), module.RUNTIME_SETTINGS.ib_gateway_mode,
        target.execution_environment, target.strategy_release,
    )


def _post(module, path, **kwargs):
    result = module.app.test_client().post(path, json={}, **kwargs)
    return result.status_code, result.data, result.content_type


@pytest.mark.parametrize("mode,port,timeout", [("paper", "7497", "17"), ("live", None, "0")])
def test_bound_routes_and_responses(strategy_module_factory, monkeypatch, mode, port, timeout):
    env = _environment(mode) | {"IB_GATEWAY_PORT": port, "IBKR_CONNECT_TIMEOUT_SECONDS": timeout}
    old = strategy_module_factory(**env)
    pilot = _pilot(monkeypatch)
    assert _configuration(pilot) == _configuration(old)
    assert pilot.IB_CONNECT_TIMEOUT_SECONDS == (17 if port else 60)
    paths = {"/v2-pilot-" + name for name in (mode, "fuse", "register", "reauthorize", "status")}
    if mode == "paper":
        paths.add("/v2-pilot-observe")
    assert _routes(pilot) == _routes(old) == {path: {"OPTIONS", "POST"} for path in paths}
    for path in paths:
        answer = _post(pilot, path)
        assert answer == _post(old, path)
        assert answer[0] == 403

    monkeypatch.setattr(auth.id_token, "verify_oauth2_token", Mock(return_value=CLAIMS))
    execute = "/v2-pilot-" + mode
    with pilot.STRATEGY_RUN_LOCK:
        assert _post(pilot, execute, headers=HEADERS)[0] == 409
        if mode == "paper":
            assert _post(pilot, "/v2-pilot-observe", headers=HEADERS)[0] == 409
    monkeypatch.setenv(PREFIX + mode.upper() + "_ENABLED", "false")
    answer = _post(pilot, execute, headers=HEADERS)
    assert answer == _post(old, execute, headers=HEADERS)
    assert answer[:2] == (404, b'{"error":"execute_disabled"}\n')


@pytest.mark.parametrize("changes,expected", [
    ({PREFIX + "SERVICE_NAME": None}, set()),
    ({"IB_GATEWAY_PORT": "4001"}, {"/v2-pilot-fuse"}),
])
def test_unbound_routes(strategy_module_factory, monkeypatch, changes, expected):
    old = strategy_module_factory(**(_environment("paper") | changes))
    pilot = _pilot(monkeypatch)
    assert _routes(pilot) == _routes(old)
    assert set(_routes(pilot)) == expected


def test_gateway_binding_and_lazy_resolution(strategy_module_factory, monkeypatch):
    env = _environment("paper")
    groups = json.loads(env["IB_ACCOUNT_GROUP_CONFIG_JSON"])
    group = groups["groups"]["default"]
    group.update(ib_client_id="23", ib_gateway_port="7497", ib_gateway_ip_mode="external",
                 ib_gateway_zone="test-zone", ib_gateway_project_id="test-project")
    old = strategy_module_factory(**(env | {"IB_ACCOUNT_GROUP_CONFIG_JSON": json.dumps(groups)}))
    pilot = _pilot(monkeypatch)
    for module in (old, pilot):
        assert (module.IB_CLIENT_ID, module.IB_PORT, module.IB_HOST) == (23, 7497, None)
        discovery = Mock()
        lookup = discovery.return_value.resolve_instance_ip
        lookup.side_effect = [None, "localhost"]
        monkeypatch.setattr(module, "get_compute_discovery", discovery)
        with pytest.raises(pilot.IBKRGatewayUnavailableError):
            module.get_ib_host()
        assert module.IB_HOST is None
        assert module.get_ib_host() == module.get_ib_host() == "localhost"
        assert lookup.call_count == 2
        lookup.assert_called_with(group["ib_gateway_instance_name"], "test-zone",
                                  project_id="test-project", prefer_internal=False)


@pytest.mark.parametrize("changes,error", [
    ({"ACCOUNT_GROUP": None}, OSError),
    ({"IB_ACCOUNT_GROUP_CONFIG_JSON": None}, OSError),
    ({"RUNTIME_TARGET_JSON": None}, OSError),
    ({"RUNTIME_TARGET_JSON": "{}"}, ValueError),
    ({"IB_GATEWAY_PORT": "65536"}, OSError),
    ({"IBKR_CASH_ONLY_EXECUTION": "typo"}, ValueError),
    ({"IBKR_RESERVED_CASH_RATIO": "nan"}, ValueError),
    ({"IBKR_LIMIT_BUY_PREMIUM_BY_SYMBOL_JSON": "[]"}, ValueError),
    ({PREFIX + "OPS_SUBJECTS": "scheduler"}, PilotWiringError),
])
def test_startup_refusals(strategy_module_factory, monkeypatch, changes, error):
    with pytest.raises(error) as old:
        strategy_module_factory(**(_environment("paper") | changes))
    with pytest.raises(error) as pilot:
        _pilot(monkeypatch)
    assert str(pilot.value) == str(old.value)


def test_pilot_import_is_isolated():
    code = """
import json
import sys
from interactive_brokers_platform.entrypoints.pilot_app import app
assert len(list(app.url_map.iter_rules())) == 6
print(json.dumps([name for name in sys.modules if name.startswith('interactive_brokers_platform.')]))
"""
    result = subprocess.run(
        [sys.executable, "-c", code], check=True, capture_output=True, text=True,
        cwd=Path(__file__).resolve().parents[1],
        env={"PATH": os.environ["PATH"], "PYTHONPATH": "src:.", **_environment("paper")},
    )
    loaded = {name.rsplit(".", 1)[-1] for name in json.loads(result.stdout.splitlines()[-1])}
    assert not loaded.intersection({
        "main", "runtime_wiring", "http_routes", "notifications_runtime", "strategy_plugins_runtime",
        "runtime_config_support", "strategy_registry", "strategy_runtime", "strategy_loader",
        "_strategy_runtime_helpers", "account_facts", "ibkr_portfolio", "ibkr_cash_observations",
        "execution_service", "runtime_broker_adapters",
        "quote_sampler", "quote_sampler_runtime", "reconciliation_reporting", "broker_reconciliation",
        "_execution_account_state", "v2_autonomous_cycle", "_v2_paper_config",
    })
    assert not any(name.startswith("v2_paper_") for name in loaded)
