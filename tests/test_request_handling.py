import hashlib
import json
import logging
import types
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

import pytest

import interactive_brokers_platform.application.execution_receipt_adapter as execution_receipt_adapter
import interactive_brokers_platform.application.http_routes as http_routes
from interactive_brokers_platform.application.cycle_result import StrategyCycleResult


@pytest.fixture(autouse=True)
def isolate_cycle_receipt_contract(monkeypatch):
    # Receipt semantics have dedicated adapter tests; these tests isolate HTTP routing/reporting.
    monkeypatch.setattr(
        execution_receipt_adapter,
        "attach_cycle_execution_receipt",
        lambda *_args, **_kwargs: None,
    )


def route_methods(strategy_module):
    return {
        rule.rule: sorted(rule.methods - {"HEAD", "OPTIONS"})
        for rule in strategy_module.app.url_map.iter_rules()
    }


def permission_probe_headers():
    return {
        "X-CloudScheduler-JobName": "ibkr-permission-probe-123",
        "X-QSL-Permission-Probe-Expires-At": (
            datetime.now(timezone.utc) + timedelta(minutes=10)
        ).isoformat(),
    }


def test_cloud_run_route_contracts_are_registered(strategy_module):
    assert route_methods(strategy_module) == {
        "/run": ["POST"],
        "/dry-run": ["GET", "POST"],
        "/paper-command-consumer": ["POST"],
        "/probe": ["POST"],
        "/quote-sample": ["POST"],
        "/v2-paper-dry-run": ["POST"],
        "/v2-paper-execute": ["POST"],
        "/v2-paper-autonomous": ["POST"],
        "/reconcile": ["POST"],
        "/settle": ["POST"],
        "/live-permission-probe": ["POST"],
        "/monitor-dispatch": ["GET", "POST"],
        "/health": ["GET"],
        "/healthz": ["GET"],
        "/static/<path:filename>": ["GET"],
    }


def test_paper_command_consumer_does_not_open_gateway_without_due_command(
    strategy_module_factory,
    monkeypatch,
    tmp_path,
):
    strategy_module = strategy_module_factory(
        IBKR_DRY_RUN_ONLY="true",
        RUNTIME_TARGET_ENABLED="false",
        IBKR_PAPER_EXECUTION_COMMAND_CONSUMER_ENABLED="true",
        IBKR_EXECUTION_COMMAND_DIR=str(tmp_path / "commands"),
        IB_ACCOUNT_GROUP_CONFIG_JSON=(
            '{"groups":{"default":{"ib_gateway_instance_name":"127.0.0.1",'
            '"ib_gateway_mode":"paper","ib_client_id":1,"account_ids":["DU123"]}}}'
        ),
        RUNTIME_TARGET_JSON=json.dumps(
            {
                "platform_id": "ibkr",
                "strategy_profile": "global_etf_rotation",
                "account_scope": "paper",
                "dry_run_only": True,
                "execution_mode": "paper",
            },
            separators=(",", ":"),
        ),
    )
    observed = {"gateway": 0}

    class ReportingAdapters:
        def build_log_context(self, **_kwargs):
            return object()

        def build_report(self, _context):
            return {}

        def log_event(self, *_args, **_kwargs):
            return None

        def persist_execution_report(self, _report):
            return "/tmp/report.json"

    monkeypatch.setattr(
        strategy_module,
        "build_composer",
        lambda **_kwargs: types.SimpleNamespace(build_reporting_adapters=lambda: ReportingAdapters()),
    )

    def fail_if_gateway_opens(**_kwargs):
        observed["gateway"] += 1
        raise AssertionError("no due command must not open IBKR Gateway")

    monkeypatch.setattr(strategy_module, "build_broker_adapters", fail_if_gateway_opens)

    with strategy_module.app.test_request_context("/paper-command-consumer", method="POST"):
        body, status, _headers = strategy_module.handle_paper_execution_command_consumer()

    assert status == 200
    assert json.loads(body)["status"] == "blocked"
    assert observed["gateway"] == 0


def test_health_route_returns_ok(strategy_module):
    with strategy_module.app.test_request_context("/health", method="GET"):
        body, status = strategy_module.health()

    assert status == 200
    assert body == "OK"


def test_platform_notification_prefix_stays_empty_for_default_account(strategy_module):
    assert strategy_module._platform_notification_prefix() == ""
    assert strategy_module._with_platform_notification_prefix("hello") == "hello"


def test_platform_notification_prefix_uses_ibkr_account_scope(strategy_module_factory):
    module = strategy_module_factory(
        ACCOUNT_GROUP="live-u00000003",
        IB_ACCOUNT_GROUP_CONFIG_JSON=(
            '{"groups":{"live-u00000003":{"ib_gateway_instance_name":"127.0.0.1",'
            '"ib_gateway_mode":"live","ib_client_id":1,"account_ids":["U00000003"]}}}'
        ),
        RUNTIME_TARGET_JSON=json.dumps(
            {
                "platform_id": "ibkr",
                "strategy_profile": "global_etf_rotation",
                "dry_run_only": False,
                "execution_mode": "live",
                "account_selector": ["U00000003"],
                "account_scope": "live-u00000003",
            },
            separators=(",", ":"),
        ),
    )

    assert module._platform_notification_prefix() == "[U00000003]"
    assert module._with_platform_notification_prefix("hello") == "[U00000003] hello"


def test_handle_request_get_is_method_not_allowed(strategy_module, monkeypatch):
    def fail_if_called():
        raise AssertionError("GET should not execute strategy")

    monkeypatch.setattr(strategy_module, "run_strategy_core", fail_if_called)

    response = strategy_module.app.test_client().get("/run")
    with strategy_module.app.test_request_context("/run", method="GET"):
        body, status = strategy_module.handle_request()

    assert response.status_code == 405
    assert (body, status) == ("Method Not Allowed", 405)


def test_handle_probe_get_is_method_not_allowed(strategy_module, monkeypatch):
    monkeypatch.setattr(
        strategy_module,
        "_handle_probe",
        lambda: (_ for _ in ()).throw(AssertionError("GET should not connect to the broker")),
    )

    response = strategy_module.app.test_client().get("/probe")
    with strategy_module.app.test_request_context("/probe", method="GET"):
        body, status = strategy_module.handle_probe()

    assert response.status_code == 405
    assert (body, status) == ("Method Not Allowed", 405)


def test_handle_request_post_executes_on_market_day(strategy_module, monkeypatch):
    observed = {"called": False}

    def fake_run_strategy_core(**_kwargs):
        observed["called"] = True
        return "OK - executed"

    monkeypatch.setattr(strategy_module, "is_market_open_now", lambda **_kwargs: True)
    monkeypatch.setattr(strategy_module, "run_strategy_core", fake_run_strategy_core)
    monkeypatch.setattr(strategy_module, "attach_cycle_execution_receipt", lambda *_args, **_kwargs: None)

    with strategy_module.app.test_request_context("/run", method="POST"):
        body, status = strategy_module.handle_request()

    assert status == 200
    assert body == "OK - executed"
    assert observed["called"] is True


def test_handle_request_sends_escalated_strategy_plugin_alert(strategy_module, monkeypatch):
    signal = types.SimpleNamespace(
        plugin="crisis_response_shadow",
        effective_mode="shadow",
        canonical_route="true_crisis",
        suggested_action="defend",
        would_trade_if_enabled=True,
        as_of="2026-05-24",
    )
    observed = {"alerts": []}

    monkeypatch.setattr(strategy_module, "is_market_open_now", lambda **_kwargs: True)
    monkeypatch.setattr(strategy_module, "load_strategy_plugin_signals", lambda: ((signal,), None))
    monkeypatch.setattr(strategy_module, "attach_strategy_plugin_report", lambda *args, **kwargs: None)

    def fake_dispatch(signals, **kwargs):
        observed["alerts"].append((tuple(signals), kwargs))
        return types.SimpleNamespace(attach_to_report=lambda _report: None)

    monkeypatch.setattr(strategy_module, "dispatch_strategy_plugin_alerts", fake_dispatch)
    monkeypatch.setattr(strategy_module, "run_strategy_core", lambda **_kwargs: "OK - executed")

    with strategy_module.app.test_request_context("/run", method="POST"):
        body, status = strategy_module.handle_request()

    assert status == 200
    assert body == "OK - executed"
    assert len(observed["alerts"]) == 1
    assert observed["alerts"][0][0] == (signal,)
    assert "ibkr" in observed["alerts"][0][1]["context_label"]
    assert observed["alerts"][0][1]["notification_settings"] is strategy_module.RUNTIME_SETTINGS
    assert observed["alerts"][0][1]["state_settings"] is not None


def test_handle_dry_run_post_uses_dry_run_override(strategy_module, monkeypatch):
    observed = {"called": False, "dry_run_only_override": None, "events": []}

    monkeypatch.setattr(strategy_module, "build_request_log_context", lambda: types.SimpleNamespace(run_id="run-001"))
    monkeypatch.setattr(strategy_module, "build_execution_report", lambda log_context, **_kwargs: {"status": "pending"})
    monkeypatch.setattr(strategy_module, "persist_execution_report", lambda report, **_kwargs: observed.setdefault("report", dict(report)) or "/tmp/runtime-report.json")
    monkeypatch.setattr(strategy_module, "emit_runtime_log", lambda context, event, **fields: observed["events"].append((event, fields)))
    monkeypatch.setattr(strategy_module, "is_market_open_now", lambda **_kwargs: True)
    monkeypatch.setattr(strategy_module, "load_strategy_plugin_signals", lambda: ((), None))
    monkeypatch.setattr(strategy_module, "attach_strategy_plugin_report", lambda *args, **kwargs: None)

    def fake_run_strategy_core(**kwargs):
        observed["called"] = True
        observed["dry_run_only_override"] = kwargs.get("dry_run_only_override")
        return "OK - dry-run"

    monkeypatch.setattr(strategy_module, "run_strategy_core", fake_run_strategy_core)

    with strategy_module.app.test_request_context("/dry-run", method="POST"):
        body, status = strategy_module.handle_dry_run()

    assert status == 200
    assert body == "Dry Run OK"
    assert observed["called"] is True
    assert observed["dry_run_only_override"] is True
    assert observed["events"][0][0] == "strategy_cycle_received"
    assert observed["events"][0][1]["execution_window"] == "dry_run"
    assert "timeout_stage" not in observed["report"].get("diagnostics", {})


def test_handle_dry_run_returns_service_unavailable_before_platform_timeout(strategy_module, monkeypatch):
    observed = {"recycles": 0}

    class ExpiredDeadline:
        def __enter__(self):
            raise strategy_module.RuntimeDeadlineExceeded("dry-run deadline exceeded")

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(strategy_module, "enforce_runtime_deadline", lambda *_args, **_kwargs: ExpiredDeadline())
    monkeypatch.setattr(
        strategy_module,
        "recycle_current_process_after_response",
        lambda: observed.__setitem__("recycles", observed["recycles"] + 1),
    )

    with strategy_module.app.test_request_context("/dry-run", method="POST"):
        body, status = strategy_module.handle_dry_run()

    assert status == 503
    assert body == "Error"
    assert observed["recycles"] == 1


@pytest.mark.parametrize("trace_header", ["a" * 32 + "/1;o=1", "SYNTHETIC_PRIVATE_HEADER"])
@pytest.mark.parametrize("stage,caller", [("market_quote", "unknown"), ("contract_qualification", "quote")])
def test_handle_dry_run_deadline_from_strategy_persists_once_and_recycles(
    strategy_module, monkeypatch, capsys, trace_header, stage, caller,
):
    observed = {"persist_calls": 0, "recycles": 0}

    monkeypatch.setattr(strategy_module, "build_request_log_context", lambda: types.SimpleNamespace(run_id="run-001"))
    report = {"status": "pending", "run_id": "run-001"}
    monkeypatch.setattr(strategy_module, "build_execution_report", lambda *_args, **_kwargs: report)
    monkeypatch.setattr(strategy_module, "classify_runtime_deadline_stage", lambda _exc: stage)
    monkeypatch.setattr(strategy_module, "classify_runtime_deadline_qualification_caller", lambda _exc: caller)
    monkeypatch.setattr(strategy_module, "PROJECT_ID", "synthetic-project")
    monkeypatch.setattr(strategy_module, "is_market_open_now", lambda **_kwargs: True)
    monkeypatch.setattr(strategy_module, "load_strategy_plugin_signals", lambda: ((), None))
    monkeypatch.setattr(strategy_module, "attach_strategy_plugin_report", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(strategy_module, "log_runtime_event", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        strategy_module,
        "run_strategy_core",
        lambda **_kwargs: (_ for _ in ()).throw(
            strategy_module.RuntimeDeadlineExceeded("SYNTHETIC_PRIVATE_EXCEPTION")
        ),
    )
    monkeypatch.setattr(
        strategy_module,
        "persist_execution_report",
        lambda *_args, **_kwargs: observed.__setitem__("persist_calls", observed["persist_calls"] + 1),
    )
    monkeypatch.setattr(
        strategy_module,
        "recycle_current_process_after_response",
        lambda: observed.__setitem__("recycles", observed["recycles"] + 1),
    )

    with strategy_module.app.test_request_context(
        "/dry-run", method="POST", headers={"X-Cloud-Trace-Context": trace_header},
    ):
        body, status = strategy_module.handle_dry_run()

    assert status == 503
    assert body == "Error"
    assert observed["persist_calls"] == 1
    assert observed["recycles"] == 1
    assert report["diagnostics"]["timeout_stage"] == stage
    assert report["diagnostics"]["timeout_qualification_caller"] == caller
    output = capsys.readouterr().out
    events = [json.loads(line) for line in output.splitlines() if line.startswith('{"severity"')]
    event = next(item for item in events if item.get("event") == "strategy_cycle_deadline_exceeded")
    assert event["timeout_stage"] == stage
    assert event["timeout_qualification_caller"] == caller
    assert event["run_id"] == "run-001"
    if trace_header.startswith("a" * 32):
        assert event["logging.googleapis.com/trace"] == "projects/synthetic-project/traces/" + "a" * 32
    else:
        assert "logging.googleapis.com/trace" not in event
    assert "SYNTHETIC_PRIVATE_EXCEPTION" not in json.dumps(event)
    assert "SYNTHETIC_PRIVATE_HEADER" not in json.dumps(event)


def test_handle_dry_run_deadline_during_plugin_setup_persists_report(strategy_module, monkeypatch):
    observed = {"reports": [], "recycles": 0}

    monkeypatch.setattr(strategy_module, "build_request_log_context", lambda: types.SimpleNamespace(run_id="run-001"))
    monkeypatch.setattr(strategy_module, "build_execution_report", lambda *_args, **_kwargs: {"status": "pending"})
    monkeypatch.setattr(
        strategy_module,
        "load_strategy_plugin_signals",
        lambda: (_ for _ in ()).throw(
            strategy_module.RuntimeDeadlineExceeded("plugin setup deadline exceeded")
        ),
    )
    monkeypatch.setattr(strategy_module, "log_runtime_event", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        strategy_module,
        "persist_execution_report",
        lambda report, **_kwargs: observed["reports"].append(dict(report)) or "/tmp/runtime-report.json",
    )
    monkeypatch.setattr(
        strategy_module,
        "recycle_current_process_after_response",
        lambda: observed.__setitem__("recycles", observed["recycles"] + 1),
    )

    with strategy_module.app.test_request_context("/dry-run", method="POST"):
        body, status = strategy_module.handle_dry_run()

    assert status == 503
    assert body == "Error"
    assert observed["recycles"] == 1
    assert len(observed["reports"]) == 1
    assert observed["reports"][0]["status"] == "error"
    assert observed["reports"][0]["diagnostics"]["failure_category"] == "strategy_deadline"


def test_successful_dry_run_report_timeout_does_not_flip_strategy_result(strategy_module, monkeypatch):
    observed = {"persist_calls": 0, "recycles": 0}

    class DeadlineContext:
        def __init__(self, operation):
            self.operation = operation

        def __enter__(self):
            if "report persistence" in self.operation:
                raise strategy_module.RuntimeDeadlineExceeded("report persistence deadline exceeded")

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(
        strategy_module,
        "enforce_runtime_deadline",
        lambda _seconds, *, operation: DeadlineContext(operation),
    )
    monkeypatch.setattr(strategy_module, "build_request_log_context", lambda: types.SimpleNamespace(run_id="run-001"))
    monkeypatch.setattr(strategy_module, "build_execution_report", lambda *_args, **_kwargs: {"status": "pending"})
    monkeypatch.setattr(strategy_module, "is_market_open_now", lambda **_kwargs: True)
    monkeypatch.setattr(strategy_module, "load_strategy_plugin_signals", lambda: ((), None))
    monkeypatch.setattr(strategy_module, "attach_strategy_plugin_report", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(strategy_module, "log_runtime_event", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(strategy_module, "run_strategy_core", lambda **_kwargs: "OK - dry-run")
    monkeypatch.setattr(
        strategy_module,
        "persist_execution_report",
        lambda *_args, **_kwargs: observed.__setitem__("persist_calls", observed["persist_calls"] + 1),
    )
    monkeypatch.setattr(
        strategy_module,
        "recycle_current_process_after_response",
        lambda: observed.__setitem__("recycles", observed["recycles"] + 1),
    )

    with strategy_module.app.test_request_context("/dry-run", method="POST"):
        body, status = strategy_module.handle_dry_run()

    assert status == 200
    assert body == "Dry Run OK"
    assert observed == {"persist_calls": 0, "recycles": 0}


def test_dry_run_composer_wires_dry_run_override_to_order_execution(strategy_module, monkeypatch):
    observed = {}

    class FakeBrokerAdapters:
        def execute_rebalance(self, *_args, **_kwargs):
            observed["called"] = True
            return (), {"mode": "dry_run"}

    def fake_build_broker_adapters(*, dry_run_only_override=None):
        observed["dry_run_only_override"] = dry_run_only_override
        return FakeBrokerAdapters()

    monkeypatch.setattr(strategy_module, "build_broker_adapters", fake_build_broker_adapters)

    runtime = strategy_module.build_composer(dry_run_only_override=True).build_rebalance_runtime()
    runtime.execute_rebalance("ib", {}, {}, {}, strategy_symbols=(), signal_metadata={})

    assert observed["called"] is True
    assert observed["dry_run_only_override"] is True


@pytest.mark.parametrize('client_id', [0,-1,None,True])
def test_read_only_connection_rejects_automatic_binding_before_building_broker(strategy_module_factory,monkeypatch,client_id):
    module=strategy_module_factory()
    monkeypatch.setattr(module,'IB_CLIENT_ID',client_id)
    monkeypatch.setattr(module,'build_broker_adapters',lambda **kwargs: pytest.fail('must stop before SDK access'))
    with pytest.raises(RuntimeError,match='configured nonzero client ID'):
        module.connect_ib(read_only=True,validate_trading_permissions=False)


def test_read_only_connection_preserves_configured_identity_without_permission_probe(strategy_module_factory,monkeypatch):
    module=strategy_module_factory();seen=[]
    monkeypatch.setattr(module,'IB_CLIENT_ID',7)
    @dataclass(frozen=True)
    class Adapter:
        connect_attempts:int=3
        def connect_ib(self,**kwargs):
            assert self.connect_attempts==1
            seen.append(kwargs);return 'synthetic-broker'
    def build(**kwargs):
        seen.append(kwargs);return Adapter()
    monkeypatch.setattr(module,'build_broker_adapters',build)
    assert module.connect_ib(read_only=True,validate_trading_permissions=False)=='synthetic-broker'
    assert seen==[{'dry_run_only_override':True},{'validate_trading_permissions':False,'redact_connection_diagnostics':True}]


def test_dry_run_composer_connects_read_only_without_permission_probe(
    strategy_module, monkeypatch
):
    observed = {}

    def fake_connect_ib(*, read_only=False, validate_trading_permissions=True):
        observed["read_only"] = read_only
        observed["validate_trading_permissions"] = validate_trading_permissions
        return object()

    monkeypatch.setattr(strategy_module, "connect_ib", fake_connect_ib)

    runtime = strategy_module.build_composer(dry_run_only_override=True).build_rebalance_runtime()
    runtime.connect_ib()

    assert observed == {"read_only": True, "validate_trading_permissions": False}


def test_probe_market_order_write_access_uses_safe_haven_not_growth_symbol(
    strategy_module, monkeypatch
):
    observed = {}

    def fake_probe(_ib, *, symbol, account_id, **_kwargs):
        observed["symbol"] = symbol
        observed["account_id"] = account_id
        return types.SimpleNamespace(warningText="")

    monkeypatch.setattr(strategy_module, "probe_order_write_access", fake_probe)
    monkeypatch.setattr(strategy_module, "SAFE_HAVEN", "BIL")
    monkeypatch.setattr(strategy_module, "ACCOUNT_IDS", ["U00000003"])
    monkeypatch.setattr(
        strategy_module,
        "resolve_reporting_managed_symbols",
        lambda: ("SOXL", "SOXX", "BIL"),
    )

    strategy_module.probe_market_order_write_access(object())

    assert observed == {"symbol": "BIL", "account_id": "U00000003"}


def test_handle_dry_run_ignores_paper_liquidate_only(strategy_module, monkeypatch):
    observed = {"called": False}

    monkeypatch.setattr(strategy_module, "build_request_log_context", lambda: types.SimpleNamespace(run_id="run-001"))
    monkeypatch.setattr(strategy_module, "build_execution_report", lambda log_context, **_kwargs: {"status": "pending"})
    monkeypatch.setattr(strategy_module, "persist_execution_report", lambda report, **_kwargs: "/tmp/runtime-report.json")
    monkeypatch.setattr(strategy_module, "emit_runtime_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(strategy_module, "is_market_open_now", lambda **_kwargs: True)
    monkeypatch.setattr(strategy_module, "load_strategy_plugin_signals", lambda: ((), None))
    monkeypatch.setattr(strategy_module, "attach_strategy_plugin_report", lambda *args, **kwargs: None)
    monkeypatch.setattr(strategy_module, "PAPER_LIQUIDATE_ONLY", True)

    def fake_run_strategy_core(**kwargs):
        observed["called"] = True
        assert kwargs.get("dry_run_only_override") is True
        return "OK - dry-run"

    monkeypatch.setattr(strategy_module, "run_strategy_core", fake_run_strategy_core)

    with strategy_module.app.test_request_context("/dry-run", method="POST"):
        body, status = strategy_module.handle_dry_run()

    assert status == 200
    assert body == "Dry Run OK"
    assert observed["called"] is True


def test_handle_dry_run_get_does_not_execute(strategy_module, monkeypatch):
    observed = {"called": False}

    monkeypatch.setattr(strategy_module, "run_strategy_core", lambda **_kwargs: observed.__setitem__("called", True))

    with strategy_module.app.test_request_context("/dry-run", method="GET"):
        body, status = strategy_module.handle_dry_run()

    assert status == 200
    assert body == "Dry Run OK - use POST to run strategy dry-run"
    assert observed["called"] is False


def test_handle_monitor_dispatch_post_dispatches_due_targets(strategy_module, monkeypatch):
    observed = {"events": []}

    monkeypatch.setattr(strategy_module, "build_request_log_context", lambda: types.SimpleNamespace(run_id="run-001"))
    monkeypatch.setattr(strategy_module, "load_monitor_targets", lambda: [{"service_name": "svc"}])

    def fake_dispatch(targets, **kwargs):
        observed["targets"] = targets
        observed["kwargs"] = kwargs
        return {"ok": True, "dispatches_due": 1, "dispatches_sent": 1, "results": [{"service_name": "svc"}]}

    monkeypatch.setattr(strategy_module, "dispatch_due_monitor_targets", fake_dispatch)
    monkeypatch.setattr(
        strategy_module,
        "log_runtime_event",
        lambda context, event, **fields: observed["events"].append((event, fields)),
    )

    with strategy_module.app.test_request_context("/monitor-dispatch", method="POST"):
        body, status = strategy_module.handle_monitor_dispatch()

    assert status == 200
    assert body["dispatches_sent"] == 1
    assert observed["targets"] == [{"service_name": "svc"}]
    assert observed["events"][0][0] == "monitor_dispatch_completed"


def test_handle_monitor_dispatch_returns_bad_gateway_when_a_target_fails(strategy_module, monkeypatch):
    monkeypatch.setattr(strategy_module, "build_request_log_context", lambda: types.SimpleNamespace(run_id="run-001"))
    monkeypatch.setattr(strategy_module, "load_monitor_targets", lambda: [{"service_name": "svc"}])
    monkeypatch.setattr(
        strategy_module,
        "dispatch_due_monitor_targets",
        lambda *_args, **_kwargs: {
            "ok": False,
            "dispatches_due": 1,
            "dispatches_sent": 1,
            "results": [{"service_name": "svc", "status_code": 503, "ok": False}],
        },
    )
    monkeypatch.setattr(strategy_module, "log_runtime_event", lambda *_args, **_kwargs: None)

    with strategy_module.app.test_request_context("/monitor-dispatch", method="POST"):
        body, status = strategy_module.handle_monitor_dispatch()

    assert status == 502
    assert body["ok"] is False


def test_handle_monitor_dispatch_recycles_only_after_local_timeout_is_aggregated(strategy_module, monkeypatch):
    observed = {"recycles": 0, "logged": False}

    monkeypatch.setattr(strategy_module, "build_request_log_context", lambda: types.SimpleNamespace(run_id="run-001"))
    monkeypatch.setattr(strategy_module, "load_monitor_targets", lambda: [{"service_name": "host-service"}])
    monkeypatch.setattr(
        strategy_module,
        "dispatch_due_monitor_targets",
        lambda *_args, **_kwargs: {
            "ok": False,
            "dispatches_due": 1,
            "dispatches_sent": 1,
            "results": [
                {
                    "service_name": "host-service",
                    "status_code": 503,
                    "ok": False,
                    "worker_recycle_required": True,
                }
            ],
        },
    )
    monkeypatch.setattr(
        strategy_module,
        "log_runtime_event",
        lambda *_args, **_kwargs: observed.__setitem__("logged", True),
    )
    monkeypatch.setattr(
        strategy_module,
        "recycle_current_process_after_response",
        lambda: observed.__setitem__("recycles", observed["recycles"] + 1),
    )

    with strategy_module.app.test_request_context("/monitor-dispatch", method="POST"):
        body, status = strategy_module.handle_monitor_dispatch()

    assert status == 502
    assert body["results"][0]["worker_recycle_required"] is True
    assert observed == {"recycles": 1, "logged": True}


def test_local_precheck_defers_worker_recycle_to_monitor_dispatch(strategy_module, monkeypatch):
    observed = {"calls": 0}

    def fake_dry_run(*, recycle_on_timeout, timeout_state):
        observed["calls"] += 1
        assert recycle_on_timeout is False
        timeout_state["worker_recycle_required"] = True
        return "Error", 503

    monkeypatch.setattr(strategy_module, "_handle_dry_run_with_deadline", fake_dry_run)

    result = strategy_module._dispatch_local_monitor({"window": "precheck"})

    assert result == {
        "status_code": 503,
        "worker_recycle_required": True,
    }
    assert observed["calls"] == 1


def test_handle_probe_checks_account_snapshot_without_success_notification(strategy_module, monkeypatch):
    observed = {"events": [], "disconnects": 0, "notifications": [], "connection_options": []}

    class FakeIB:
        def disconnect(self):
            observed["disconnects"] += 1

    snapshot = types.SimpleNamespace(
        buying_power=123.0,
        total_equity=456.0,
        positions=(types.SimpleNamespace(symbol="SOXL"),),
    )

    monkeypatch.setattr(strategy_module, "build_request_log_context", lambda: types.SimpleNamespace(run_id="run-001"))
    monkeypatch.setattr(strategy_module, "build_execution_report", lambda log_context, **_kwargs: {"status": "pending"})
    monkeypatch.setattr(
        strategy_module,
        "persist_execution_report",
        lambda report, **_kwargs: observed.setdefault("report", dict(report)) or "/tmp/runtime-report.json",
    )
    monkeypatch.setattr(
        strategy_module,
        "log_runtime_event",
        lambda context, event, **fields: observed["events"].append((event, fields)),
    )
    monkeypatch.setattr(
        strategy_module,
        "load_strategy_plugin_signals",
        lambda: (_ for _ in ()).throw(AssertionError("health probe should not load strategy plugins")),
    )
    monkeypatch.setattr(
        strategy_module,
        "attach_strategy_plugin_report",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("health probe should not attach strategy plugin reports")),
    )
    def fake_connect_ib(*, read_only=False, validate_trading_permissions=True):
        observed["connection_options"].append(
            {
                "read_only": read_only,
                "validate_trading_permissions": validate_trading_permissions,
            }
        )
        return FakeIB()

    monkeypatch.setattr(strategy_module, "connect_ib", fake_connect_ib)
    monkeypatch.setattr(strategy_module, "build_portfolio_snapshot", lambda ib: snapshot)
    monkeypatch.setattr(
        strategy_module,
        "publish_notification",
        lambda **_kwargs: observed["notifications"].append(_kwargs),
    )

    with strategy_module.app.test_request_context("/probe", method="POST"):
        body, status = strategy_module.handle_probe()

    assert status == 200
    assert body == "Probe OK"
    assert [event for event, _fields in observed["events"]] == [
        "health_probe_received",
        "health_probe_completed",
    ]
    assert observed["report"]["status"] == "ok"
    assert observed["report"]["summary"]["buying_power"] == 123.0
    assert observed["report"]["summary"]["total_equity"] == 456.0
    assert observed["report"]["summary"]["positions_count"] == 1
    assert observed["disconnects"] == 1
    assert observed["notifications"] == []
    assert observed["connection_options"] == [
        {"read_only": True, "validate_trading_permissions": False}
    ]


@pytest.mark.parametrize(
    ("selector", "account_ids", "publishes_facts"),
    [
        (("U00000001",), ("U00000001",), True),
        (("U00000002",), ("U00000001",), False),
        (("U00000001",), ("U00000001", "U00000002"), False),
        (("default",), ("U00000001",), False),
    ],
)
def test_probe_projects_only_target_bound_facts_without_market_or_strategy_gate(
    strategy_module_factory, monkeypatch, selector, account_ids, publishes_facts
):
    strategy_module = strategy_module_factory()
    monkeypatch.setattr(
        strategy_module,
        "RUNTIME_SETTINGS",
        replace(
            strategy_module.RUNTIME_SETTINGS,
            runtime_target=replace(
                strategy_module.RUNTIME_SETTINGS.runtime_target,
                account_selector=selector,
            ),
        ),
    )
    snapshot = types.SimpleNamespace(
        as_of=datetime(2026, 9, 30, 20, tzinfo=timezone(timedelta(hours=8))),
        metadata={
            "account_ids": account_ids,
            "total_equity_source": "broker_net_liquidation",
            "broker_net_liquidation": "1234.50",
            "cash_balances": (
                {
                    "account_id": "U00000001",
                    "currency": "USD",
                    "NetLiquidation": "1234.50",
                    "CashBalance": "0",
                },
                {
                    "account_id": "U00000001",
                    "currency": "HKD",
                    "$LEDGER-TotalCashBalance": "-4.25",
                },
            ),
        },
        positions=(),
        buying_power=9999.0,
        total_equity=9998.0,
    )
    observed = {
        "snapshot_reads": 0,
        "disconnects": 0,
        "facts": None,
        "scope": None,
        "connection_options": [],
    }

    class FakeIB:
        def disconnect(self):
            observed["disconnects"] += 1

    monkeypatch.setattr(strategy_module, "build_request_log_context", lambda: object())
    monkeypatch.setattr(
        strategy_module,
        "build_execution_report",
        lambda *_args, **_kwargs: {"status": "pending", "account_scope": "scope-fixture"},
    )
    monkeypatch.setattr(
        strategy_module,
        "persist_execution_report",
        lambda report, **_kwargs: observed.update(
            facts=report.get("summary", {}).get("account_facts"),
            scope=report.get("account_scope"),
        ) or "/tmp/runtime-report.json",
    )
    monkeypatch.setattr(strategy_module, "log_runtime_event", lambda *_args, **_kwargs: None)
    def connect_read_only(**kwargs):
        observed["connection_options"].append(kwargs)
        return FakeIB()

    monkeypatch.setattr(strategy_module, "connect_ib", connect_read_only)

    def read_snapshot(_ib):
        observed["snapshot_reads"] += 1
        return snapshot

    monkeypatch.setattr(strategy_module, "build_portfolio_snapshot", read_snapshot)
    monkeypatch.setattr(
        strategy_module,
        "is_market_open_now",
        lambda **_kwargs: pytest.fail("read-only probe must not consult the strategy market gate"),
    )
    monkeypatch.setattr(
        strategy_module,
        "run_strategy_core",
        lambda **_kwargs: pytest.fail("read-only probe must not run strategy execution"),
    )

    with strategy_module.app.test_request_context("/probe", method="POST"):
        body, status = strategy_module.handle_probe()

    assert (body, status) == ("Probe OK", 200)
    assert observed["snapshot_reads"] == 1
    assert observed["disconnects"] == 1
    assert observed["scope"] == "scope-fixture"
    assert observed["connection_options"] == [
        {"read_only": True, "validate_trading_permissions": False}
    ]
    if publishes_facts:
        assert observed["facts"]["account_ids"] == ["U00000001"]
        assert observed["facts"]["net_assets"] == "1234.50"
        assert observed["facts"]["cash"] == [
            {"currency": "USD", "cash_balance": "0", "source_tag": "CashBalance"},
            {
                "currency": "HKD",
                "cash_balance": "-4.25",
                "source_tag": "$LEDGER-TotalCashBalance",
            },
        ]
    else:
        assert observed["facts"] is None


def test_handle_probe_connect_timeout_sends_concise_connection_notification(strategy_module, monkeypatch):
    observed = {"events": [], "notifications": []}
    timeout_message = (
        "IBKR API handshake timed out after TCP preflight succeeded "
        "for 172.16.159.2:4001 clientId=231"
    )

    monkeypatch.setattr(strategy_module, "build_request_log_context", lambda: types.SimpleNamespace(run_id="run-001"))
    monkeypatch.setattr(strategy_module, "build_execution_report", lambda log_context, **_kwargs: {"status": "pending"})
    monkeypatch.setattr(
        strategy_module,
        "persist_execution_report",
        lambda report, **_kwargs: observed.setdefault("report", dict(report)) or "/tmp/runtime-report.json",
    )
    monkeypatch.setattr(
        strategy_module,
        "log_runtime_event",
        lambda context, event, **fields: observed["events"].append((event, fields)),
    )
    monkeypatch.setattr(
        strategy_module,
        "load_strategy_plugin_signals",
        lambda: (_ for _ in ()).throw(AssertionError("health probe should not load strategy plugins")),
    )
    monkeypatch.setattr(
        strategy_module,
        "attach_strategy_plugin_report",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("health probe should not attach strategy plugin reports")),
    )
    monkeypatch.setattr(
        strategy_module,
        "connect_ib",
        lambda **_kwargs: (_ for _ in ()).throw(TimeoutError(timeout_message)),
    )
    monkeypatch.setattr(
        strategy_module,
        "publish_notification",
        lambda **kwargs: observed["notifications"].append(kwargs),
    )

    with strategy_module.app.test_request_context("/probe", method="POST"):
        body, status = strategy_module.handle_probe()

    assert status == 500
    assert body == "Error"
    assert observed["report"]["status"] == "error"
    assert observed["report"]["errors"][0]["stage"] == "health_probe"
    assert observed["report"]["errors"][0]["failure_category"] == "ibkr_connection"
    assert [event for event, _fields in observed["events"]] == [
        "health_probe_received",
        "health_probe_failed",
    ]
    assert observed["events"][1][1]["failure_category"] == "ibkr_connection"
    assert len(observed["notifications"]) == 1
    detailed_text = observed["notifications"][0]["detailed_text"]
    assert "IBKR" in detailed_text
    assert timeout_message in detailed_text
    assert "Traceback" not in detailed_text


def test_handle_probe_failure_sends_notification(strategy_module, monkeypatch):
    observed = {"events": [], "notifications": []}

    monkeypatch.setattr(strategy_module, "build_request_log_context", lambda: types.SimpleNamespace(run_id="run-001"))
    monkeypatch.setattr(strategy_module, "build_execution_report", lambda log_context, **_kwargs: {"status": "pending"})
    monkeypatch.setattr(strategy_module, "persist_execution_report", lambda report, **_kwargs: observed.setdefault("report", dict(report)) or "/tmp/runtime-report.json")
    monkeypatch.setattr(
        strategy_module,
        "log_runtime_event",
        lambda context, event, **fields: observed["events"].append((event, fields)),
    )
    monkeypatch.setattr(strategy_module, "load_strategy_plugin_signals", lambda: ((), None))
    monkeypatch.setattr(strategy_module, "attach_strategy_plugin_report", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        strategy_module,
        "connect_ib",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("probe failed")),
    )
    monkeypatch.setattr(
        strategy_module,
        "publish_notification",
        lambda **kwargs: observed["notifications"].append(kwargs),
    )

    with strategy_module.app.test_request_context("/probe", method="POST"):
        body, status = strategy_module.handle_probe()

    assert status == 500
    assert body == "Error"
    assert observed["report"]["status"] == "error"
    assert observed["report"]["errors"][0]["stage"] == "health_probe"
    assert [event for event, _fields in observed["events"]] == [
        "health_probe_received",
        "health_probe_failed",
    ]
    assert len(observed["notifications"]) == 1
    assert "probe failed" in observed["notifications"][0]["detailed_text"]


def test_build_extra_notification_lines_includes_account_id(strategy_module):
    lines = strategy_module.build_extra_notification_lines(("plugin-line",))
    assert any("U00000003" in line for line in lines)
    assert all("plugin-line" not in line for line in lines)


def test_build_extra_notification_lines_includes_plugin_error(strategy_module_factory):
    strategy_module = strategy_module_factory(NOTIFY_LANG="zh")
    lines = strategy_module.build_extra_notification_lines(
        (),
        strategy_plugin_error="ValueError: bad config",
    )
    assert any("插件信号未加载" in line for line in lines)
    assert any("插件配置校验失败" in line for line in lines)


def test_handle_request_skips_overlapping_post(strategy_module, monkeypatch):
    observed = {}

    def fail_if_called():
        raise AssertionError("overlapping request should not execute strategy")

    monkeypatch.setattr(strategy_module, "run_strategy_core", fail_if_called)
    monkeypatch.setattr(
        strategy_module,
        "persist_execution_report",
        lambda report: observed.setdefault("report", dict(report)) or "/tmp/runtime-report.json",
    )

    strategy_module.STRATEGY_RUN_LOCK.acquire()
    try:
        with strategy_module.app.test_request_context("/run", method="POST"):
            body, status = strategy_module.handle_request()
    finally:
        strategy_module.STRATEGY_RUN_LOCK.release()

    assert status == 200
    assert body == "Already Running"
    assert observed["report"]["status"] == "skipped"
    assert observed["report"]["diagnostics"]["skip_reason"] == "already_running"


def test_handle_request_emits_structured_runtime_events(strategy_module, monkeypatch):
    observed = []

    monkeypatch.setattr(strategy_module, "build_run_id", lambda: "run-001")
    monkeypatch.setattr(
        strategy_module,
        "emit_runtime_log",
        lambda context, event, **fields: observed.append((context.run_id, event, fields)),
    )
    monkeypatch.setattr(strategy_module, "is_market_open_now", lambda **_kwargs: True)
    monkeypatch.setattr(strategy_module, "run_strategy_core", lambda **_kwargs: "OK - executed")

    with strategy_module.app.test_request_context(
        "/",
        method="POST",
        headers={"X-Cloud-Trace-Context": "trace-123/1;o=1"},
    ):
        body, status = strategy_module.handle_request()

    assert status == 200
    assert body == "OK - executed"
    assert [event for _run_id, event, _fields in observed] == [
        "strategy_cycle_received",
        "strategy_cycle_started",
        "strategy_cycle_completed",
    ]
    assert all(run_id == "run-001" for run_id, _event, _fields in observed)
    assert observed[0][2]["http_method"] == "POST"


def test_handle_request_persists_machine_readable_report(strategy_module, monkeypatch):
    observed = {}

    monkeypatch.setattr(strategy_module, "build_run_id", lambda: "run-001")
    monkeypatch.setattr(strategy_module, "is_market_open_now", lambda **_kwargs: True)
    monkeypatch.setattr(strategy_module, "run_strategy_core", lambda **_kwargs: "OK - executed")
    monkeypatch.setattr(
        strategy_module,
        "persist_execution_report",
        lambda report: observed.setdefault("report", dict(report)) or "/tmp/runtime-report.json",
    )

    with strategy_module.app.test_request_context("/run", method="POST"):
        body, status = strategy_module.handle_request()

    assert status == 200
    assert body == "OK - executed"
    assert observed["report"]["status"] == "ok"
    assert observed["report"]["strategy_profile"] == strategy_module.STRATEGY_PROFILE
    assert observed["report"]["summary"]["strategy_display_name"] == strategy_module.STRATEGY_DISPLAY_NAME
    assert observed["report"]["summary"]["strategy_display_name_localized"] == strategy_module.strategy_display_name
    assert observed["report"]["run_source"] == "cloud_run"
    assert observed["report"]["account_scope"] == strategy_module.ACCOUNT_GROUP
    assert observed["report"]["summary"]["signal_source"] == strategy_module.STRATEGY_SIGNAL_SOURCE
    assert observed["report"]["summary"]["execution_timing_contract"] == "next_trading_day"
    assert observed["report"]["summary"]["signal_date"]
    assert observed["report"]["summary"]["effective_date"]


def test_execution_report_prefers_configured_managed_symbols_without_ranking_pool(strategy_module_factory):
    module = strategy_module_factory(STRATEGY_PROFILE="soxl_soxx_trend_income")
    report = module.build_execution_report(module.RUNTIME_LOG_CONTEXT.with_run("run-001"))

    assert report["summary"]["managed_symbols"] == [
        "SOXL",
        "SOXX",
        "BOXX",
        "SCHD",
        "DGRO",
        "SGOV",
        "SPYI",
        "QQQI",
    ]
    assert report["summary"]["safe_haven"] == "BIL"
    assert report["summary"]["execution_timing_contract"] == "next_trading_day"


def test_handle_request_enriches_runtime_report_with_cycle_details(strategy_module_factory, monkeypatch):
    strategy_module = strategy_module_factory(IBKR_DRY_RUN_ONLY="false")
    monkeypatch.setattr(
        strategy_module,
        "RUNTIME_SETTINGS",
        replace(
            strategy_module.RUNTIME_SETTINGS,
            runtime_target=replace(
                strategy_module.RUNTIME_SETTINGS.runtime_target,
                account_selector=("DU123",),
            ),
        ),
    )
    observed = {}

    monkeypatch.setattr(strategy_module, "build_run_id", lambda: "run-001")
    monkeypatch.setattr(strategy_module, "is_market_open_now", lambda **_kwargs: True)

    def fake_run_strategy_core(**_kwargs):
        return StrategyCycleResult(
            result="OK - executed",
            account_facts={"schema_version": "ibkr_account_snapshot.v1", "account_ids": ["DU123"]},
            execution_summary={
                "execution_status": "executed",
                "orders_submitted": [{"symbol": "AAA"}],
                "orders_skipped": [],
                "price_source_mode": "mixed_market_quote_snapshot_close",
                "snapshot_price_fallback_used": True,
                "snapshot_price_fallback_count": 1,
                "snapshot_price_fallback_symbols": ["AAA"],
            },
            reconciliation_record_path="/tmp/reconciliation.json",
        )

    monkeypatch.setattr(strategy_module, "run_strategy_core", fake_run_strategy_core)
    monkeypatch.setattr(
        strategy_module,
        "persist_execution_report",
        lambda report: observed.setdefault("report", dict(report)) or "/tmp/runtime-report.json",
    )

    with strategy_module.app.test_request_context("/run", method="POST"):
        body, status = strategy_module.handle_request()

    assert status == 200
    assert body == "OK - executed"
    assert observed["report"]["summary"]["execution_status"] == "executed"
    assert observed["report"]["summary"]["account_facts"] == {
        "schema_version": "ibkr_account_snapshot.v1", "account_ids": ["DU123"]
    }
    assert observed["report"]["summary"]["orders_submitted_count"] == 1
    assert observed["report"]["summary"]["orders_previewed_count"] == 0
    assert observed["report"]["summary"]["dry_run_order_preview_available"] is False
    assert observed["report"]["summary"]["snapshot_price_fallback_used"] is True
    assert observed["report"]["summary"]["snapshot_price_fallback_count"] == 1
    assert observed["report"]["diagnostics"]["price_source_mode"] == "mixed_market_quote_snapshot_close"
    assert observed["report"]["diagnostics"]["snapshot_price_fallback_symbols"] == ["AAA"]
    assert observed["report"]["artifacts"]["reconciliation_record_path"] == "/tmp/reconciliation.json"


def test_cycle_summary_omits_account_facts_unless_selector_matches(strategy_module, monkeypatch):
    cycle_result = StrategyCycleResult(
        result="OK",
        account_facts={"account_ids": ["DU123"], "cash": []},
    )
    monkeypatch.setattr(
        strategy_module,
        "RUNTIME_SETTINGS",
        types.SimpleNamespace(runtime_target=types.SimpleNamespace(account_selector=("DU456",))),
    )
    summary = strategy_module._build_cycle_report_summary(cycle_result, {}, {}, dry_run=False)
    assert "account_facts" not in summary

    monkeypatch.setattr(
        strategy_module,
        "RUNTIME_SETTINGS",
        types.SimpleNamespace(runtime_target=types.SimpleNamespace(account_selector=("default",))),
    )
    summary = strategy_module._build_cycle_report_summary(cycle_result, {}, {}, dry_run=False)
    assert "account_facts" not in summary


def test_handle_request_marks_blocked_cycle_as_report_error_without_http_retry(
    strategy_module_factory,
    monkeypatch,
):
    strategy_module = strategy_module_factory(IBKR_DRY_RUN_ONLY="false")
    observed = {"events": []}

    monkeypatch.setattr(strategy_module, "build_run_id", lambda: "run-blocked")
    monkeypatch.setattr(strategy_module, "is_market_open_now", lambda **_kwargs: True)
    monkeypatch.setattr(
        strategy_module,
        "run_strategy_core",
        lambda **_kwargs: StrategyCycleResult(
            result="Blocked - no equity",
            execution_summary={
                "execution_status": "blocked",
                "no_op_reason": "no_equity",
            },
        ),
    )
    monkeypatch.setattr(
        strategy_module,
        "persist_execution_report",
        lambda report: observed.setdefault("report", dict(report)) or "/tmp/runtime-report.json",
    )
    monkeypatch.setattr(
        strategy_module,
        "log_runtime_event",
        lambda _context, event, **fields: observed["events"].append((event, fields)),
    )

    with strategy_module.app.test_request_context("/run", method="POST"):
        body, status = strategy_module.handle_request()

    assert status == 200
    assert body == "Blocked - no equity"
    assert observed["report"]["status"] == "error"
    assert observed["report"]["summary"]["execution_status"] == "blocked"
    assert observed["report"]["diagnostics"]["failure_category"] == "strategy_execution_blocked"
    assert observed["events"][-1][0] == "strategy_cycle_blocked"
    assert observed["events"][-1][1]["severity"] == "ERROR"


def test_handle_request_keeps_expected_execution_guard_as_success(
    strategy_module_factory,
    monkeypatch,
):
    strategy_module = strategy_module_factory(IBKR_DRY_RUN_ONLY="false")
    observed = {"events": []}

    monkeypatch.setattr(strategy_module, "build_run_id", lambda: "run-pending-order")
    monkeypatch.setattr(strategy_module, "is_market_open_now", lambda **_kwargs: True)
    monkeypatch.setattr(
        strategy_module,
        "run_strategy_core",
        lambda **_kwargs: StrategyCycleResult(
            result="Blocked - pending order",
            execution_summary={
                "execution_status": "blocked",
                "no_op_reason": "pending_orders_detected:AAA",
            },
        ),
    )
    monkeypatch.setattr(
        strategy_module,
        "persist_execution_report",
        lambda report: observed.setdefault("report", dict(report)) or "/tmp/runtime-report.json",
    )
    monkeypatch.setattr(
        strategy_module,
        "log_runtime_event",
        lambda _context, event, **fields: observed["events"].append((event, fields)),
    )

    with strategy_module.app.test_request_context("/run", method="POST"):
        body, status = strategy_module.handle_request()

    assert status == 200
    assert body == "Blocked - pending order"
    assert observed["report"]["status"] == "ok"
    assert "failure_category" not in observed["report"]["diagnostics"]
    assert observed["events"][-1][0] == "strategy_cycle_completed"
    assert observed["events"][-1][1]["severity"] == "INFO"


def test_cycle_report_summary_counts_dry_run_order_previews(strategy_module):
    cycle_result = StrategyCycleResult(result="Precheck OK")
    execution_summary = {
        "execution_status": "dry_run",
        "orders_submitted": [{"symbol": "AAA"}, {"symbol": "BBB"}],
        "orders_skipped": [{"symbol": "CCC", "reason": "min_notional"}],
        "quote_snapshot": {"quotes": [{"symbol": "AAA", "last_price": 100.0}]},
    }

    summary = strategy_module._build_cycle_report_summary(
        cycle_result,
        execution_summary,
        {},
        dry_run=True,
    )

    assert summary["orders_submitted_count"] == 2
    assert summary["orders_previewed_count"] == 2
    assert summary["orders_skipped_count"] == 1
    assert summary["dry_run_order_preview_available"] is True
    assert summary["quote_snapshot"]["quotes"][0]["symbol"] == "AAA"


def test_notification_delivery_log_summary_records_sent_dry_run_without_raw_text(strategy_module):
    payload = strategy_module._build_notification_delivery_log_for_report(
        platform="interactive_brokers",
        strategy_profile="hk_low_vol_dividend_quality_snapshot",
        run_id="run-001",
        dry_run=True,
        orders_previewed_count=2,
        delivery_events=[
            {
                "sink": "telegram",
                "delivery_status": "sent",
                "compact_text_sha256": "a" * 64,
                "compact_text_length": 42,
            }
        ],
    )

    assert payload["notification_schema_version"] == "hk_live_enablement_notification.v1"
    assert payload["notification_event_type"] == "hk_snapshot_live_enablement_dry_run"
    assert payload["notification_correlation_id"] == "run-001"
    assert payload["locales"] == ["en", "zh-Hans"]
    assert payload["profile"] == "hk_low_vol_dividend_quality_snapshot"
    assert payload["platform"] == "interactive_brokers"
    assert payload["orders_previewed"] == 2
    assert payload["notification_redacts_sensitive_fields"] is True
    assert "compact_text" not in payload["delivery_events"][0]


def test_notification_delivery_log_summary_stays_empty_without_sent_event(strategy_module):
    payload = strategy_module._build_notification_delivery_log_for_report(
        platform="interactive_brokers",
        strategy_profile="hk_low_vol_dividend_quality_snapshot",
        run_id="run-001",
        dry_run=True,
        orders_previewed_count=2,
        delivery_events=[],
    )

    assert payload == {}


def test_notification_delivery_summary_keeps_failed_transport_receipt(strategy_module):
    payload = strategy_module._build_notification_delivery_summary(
        [
            {
                "sink": "telegram",
                "delivery_status": "failed",
                "transport_acknowledged": False,
                "error_type": "RuntimeError",
                "compact_text_sha256": "a" * 64,
                "compact_text_length": 42,
            }
        ]
    )

    assert payload["attempted_count"] == 1
    assert payload["sent_count"] == 0
    assert payload["failed_count"] == 1
    assert payload["all_acknowledged"] is False
    assert payload["delivery_events"][0]["error_type"] == "RuntimeError"
    assert "compact_text" not in payload["delivery_events"][0]


def test_handle_request_post_returns_market_closed_when_schedule_empty(strategy_module, monkeypatch):
    observed = {}

    def fail_if_called():
        raise AssertionError("Closed market should not execute strategy")

    monkeypatch.setattr(strategy_module, "is_market_open_now", lambda **_kwargs: False)
    monkeypatch.setattr(strategy_module, "run_strategy_core", fail_if_called)
    monkeypatch.setattr(
        strategy_module,
        "persist_execution_report",
        lambda report: observed.setdefault("report", dict(report)) or "/tmp/runtime-report.json",
    )

    with strategy_module.app.test_request_context("/run", method="POST"):
        body, status = strategy_module.handle_request()

    assert status == 200
    assert body == "Market Closed"
    assert observed["report"]["status"] == "skipped"
    assert observed["report"]["diagnostics"]["skip_reason"] == "market_closed"


def test_handle_request_error_persists_machine_readable_report(strategy_module, monkeypatch):
    observed = {"messages": []}

    monkeypatch.setattr(strategy_module, "build_run_id", lambda: "run-001")
    monkeypatch.setattr(strategy_module, "is_market_open_now", lambda **_kwargs: True)
    monkeypatch.setattr(
        strategy_module,
        "run_strategy_core",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    monkeypatch.setattr(
        strategy_module,
        "persist_execution_report",
        lambda report: observed.setdefault("report", dict(report)) or "/tmp/runtime-report.json",
    )
    monkeypatch.setattr(strategy_module, "send_tg_message", lambda message: observed["messages"].append(message))

    with strategy_module.app.test_request_context("/run", method="POST"):
        body, status = strategy_module.handle_request()

    assert status == 500
    assert body == "Error"
    assert observed["report"]["status"] == "error"
    assert observed["report"]["errors"][0]["stage"] == "strategy_cycle"
    assert observed["report"]["errors"][0]["error_type"] == "RuntimeError"
    assert len(observed["messages"]) == 1


def test_handle_request_classifies_gateway_connection_failure_as_unavailable(strategy_module, monkeypatch):
    observed = {"events": [], "notifications": []}

    monkeypatch.setattr(strategy_module, "is_market_open_now", lambda **_kwargs: True)
    monkeypatch.setattr(
        strategy_module,
        "run_strategy_core",
        lambda **_kwargs: (_ for _ in ()).throw(
            strategy_module.IBKRGatewayUnavailableError(
                "TCP preflight failed: connection refused"
            )
        ),
    )
    monkeypatch.setattr(
        strategy_module,
        "persist_execution_report",
        lambda report: observed.setdefault("report", dict(report)) or "/tmp/runtime-report.json",
    )
    monkeypatch.setattr(
        strategy_module,
        "log_runtime_event",
        lambda _context, event, **fields: observed["events"].append((event, fields)),
    )
    monkeypatch.setattr(
        strategy_module,
        "publish_notification",
        lambda **kwargs: observed["notifications"].append(kwargs),
    )

    with strategy_module.app.test_request_context("/run", method="POST"):
        body, status = strategy_module.handle_request()

    assert status == 503
    assert body == "Error"
    assert observed["report"]["status"] == "error"
    assert observed["report"]["errors"][0]["stage"] == "ibkr_connect"
    assert observed["report"]["errors"][0]["failure_category"] == "ibkr_gateway_unavailable"
    assert observed["report"]["diagnostics"]["failure_category"] == "ibkr_gateway_unavailable"
    assert observed["events"][-1][0] == "ibkr_gateway_connect_failed"
    assert observed["events"][-1][1]["failure_category"] == "ibkr_gateway_unavailable"
    assert len(observed["notifications"]) == 1


def test_handle_request_classifies_gateway_read_only_as_trading_permission_failure(
    strategy_module,
    monkeypatch,
):
    observed = {"events": [], "notifications": []}

    monkeypatch.setattr(strategy_module, "is_market_open_now", lambda **_kwargs: True)
    monkeypatch.setattr(
        strategy_module,
        "run_strategy_core",
        lambda **_kwargs: (_ for _ in ()).throw(
            strategy_module.IBKRTradingPermissionError(
                "IB Gateway API is in Read-Only mode; live execution is disabled."
            )
        ),
    )
    monkeypatch.setattr(
        strategy_module,
        "persist_execution_report",
        lambda report: observed.setdefault("report", dict(report)) or "/tmp/runtime-report.json",
    )
    monkeypatch.setattr(
        strategy_module,
        "log_runtime_event",
        lambda _context, event, **fields: observed["events"].append((event, fields)),
    )
    monkeypatch.setattr(
        strategy_module,
        "publish_notification",
        lambda **kwargs: observed["notifications"].append(kwargs),
    )

    with strategy_module.app.test_request_context("/run", method="POST"):
        body, status = strategy_module.handle_request()

    assert status == 503
    assert body == "Error"
    assert observed["report"]["status"] == "error"
    assert observed["report"]["errors"][0]["stage"] == "ibkr_trading_permission"
    assert observed["report"]["diagnostics"]["failure_category"] == "ibkr_trading_permission"
    assert observed["events"][-1][0] == "ibkr_trading_permission_failed"
    assert observed["events"][-1][1]["severity"] == "ERROR"
    assert len(observed["notifications"]) == 1


def test_handle_request_does_not_misclassify_unrelated_timeout_as_gateway_failure(strategy_module, monkeypatch):
    observed = {"events": []}

    monkeypatch.setattr(strategy_module, "is_market_open_now", lambda **_kwargs: True)
    monkeypatch.setattr(
        strategy_module,
        "run_strategy_core",
        lambda **_kwargs: (_ for _ in ()).throw(TimeoutError("snapshot storage timed out")),
    )
    monkeypatch.setattr(
        strategy_module,
        "persist_execution_report",
        lambda report: observed.setdefault("report", dict(report)) or "/tmp/runtime-report.json",
    )
    monkeypatch.setattr(
        strategy_module,
        "log_runtime_event",
        lambda _context, event, **fields: observed["events"].append((event, fields)),
    )
    monkeypatch.setattr(strategy_module, "publish_notification", lambda **_kwargs: None)

    with strategy_module.app.test_request_context("/run", method="POST"):
        body, status = strategy_module.handle_request()

    assert status == 500
    assert body == "Error"
    assert observed["report"]["errors"][0]["stage"] == "strategy_cycle"
    assert observed["events"][-1][0] == "strategy_cycle_failed"


def test_run_strategy_core_allows_multiple_runs_in_same_process(strategy_module, monkeypatch):
    observed = {"connect_calls": 0, "disconnect_calls": 0, "messages": []}

    class FakeIB:
        def isConnected(self):
            return True

        def disconnect(self):
            observed["disconnect_calls"] += 1

    def fake_connect_ib(*, read_only=False, validate_trading_permissions=True):
        observed["connect_calls"] += 1
        observed.setdefault("connection_options", []).append(
            {
                "read_only": read_only,
                "validate_trading_permissions": validate_trading_permissions,
            }
        )
        return FakeIB()

    monkeypatch.setattr(strategy_module, "connect_ib", fake_connect_ib)
    monkeypatch.setattr(strategy_module, "get_current_portfolio", lambda ib: ({}, {"equity": 1000.0, "buying_power": 500.0}))
    monkeypatch.setattr(strategy_module, "compute_signals", lambda ib, holdings: (None, "daily-check", False, "SPY:✅"))
    monkeypatch.setattr(strategy_module, "send_tg_message", lambda message: observed["messages"].append(message))

    first = strategy_module.run_strategy_core()
    second = strategy_module.run_strategy_core()

    assert first.result == "OK - no-op"
    assert second.result == "OK - no-op"
    assert observed["connect_calls"] == 2
    assert observed["disconnect_calls"] == 2
    assert observed["messages"] == []


def test_send_tg_message_uses_cycle_channel_sender(strategy_module, monkeypatch):
    observed = {}
    monkeypatch.setattr(strategy_module, "TG_TOKEN", "token")
    monkeypatch.setattr(strategy_module, "TG_CHAT_ID", "chat-id")
    monkeypatch.setattr(
        "quant_platform_kit.notifications.cycle_channel.build_cycle_sender",
        lambda **kwargs: (
            observed.setdefault("sender_config", kwargs),
            lambda message: (observed.setdefault("message", message), False)[1],
        )[1],
    )

    sent = strategy_module.send_tg_message("hello")

    assert sent is False
    assert observed == {
        "sender_config": {
            "channel": "telegram",
            "telegram_token": "token",
            "telegram_chat_id": "chat-id",
            "webhook_url": None,
        },
        "message": "hello",
    }


def test_global_telegram_chat_id_is_used(strategy_module_factory):
    module = strategy_module_factory(
        GLOBAL_TELEGRAM_CHAT_ID="shared-chat-id",
    )

    assert module.TG_CHAT_ID == "shared-chat-id"


def test_handle_request_runtime_error_fallback_sends_telegram(strategy_module, monkeypatch):
    sent_payloads = []

    class FakeResponse:
        status_code = 200
        text = "ok"

    def fake_post(_url, *, json, timeout):
        sent_payloads.append((json, timeout))
        return FakeResponse()

    monkeypatch.setattr(strategy_module, "_handle_request", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(strategy_module, "TG_TOKEN", "token-1")
    monkeypatch.setattr(strategy_module, "TG_CHAT_ID", "chat-1")
    monkeypatch.setenv("STRATEGY_PLUGIN_ALERT_TELEGRAM_BOT_TOKEN", "plugin-token")
    monkeypatch.setenv("STRATEGY_PLUGIN_ALERT_TELEGRAM_CHAT_IDS", "plugin-chat")
    monkeypatch.setattr(strategy_module.requests, "post", fake_post)

    with strategy_module.app.test_request_context("/run", method="POST"):
        body, status = strategy_module.handle_request()

    assert status == 500
    assert body == "Error"
    assert len(sent_payloads) == 1
    assert sent_payloads[0][0]["chat_id"] == "chat-1"
    assert "IBKR strategy run failed" in sent_payloads[0][0]["text"]
    assert "boom" not in sent_payloads[0][0]["text"]


def test_handle_request_runtime_error_fallback_uses_chinese_copy(strategy_module_factory, monkeypatch):
    strategy_module = strategy_module_factory(NOTIFY_LANG="zh")
    sent_payloads = []

    class FakeResponse:
        status_code = 200
        text = "ok"

    def fake_post(_url, *, json, timeout):
        sent_payloads.append((json, timeout))
        return FakeResponse()

    monkeypatch.setattr(strategy_module, "_handle_request", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(strategy_module, "TG_TOKEN", "token-1")
    monkeypatch.setattr(strategy_module, "TG_CHAT_ID", "chat-1")
    monkeypatch.setattr(strategy_module.requests, "post", fake_post)

    with strategy_module.app.test_request_context("/run", method="POST"):
        body, status = strategy_module.handle_request()

    assert status == 500
    assert body == "Error"
    text = sent_payloads[0][0]["text"]
    assert "IBKR 策略运行失败" in text
    assert "运行目标：" in text
    assert "boom" not in text


def test_handle_request_runtime_error_fallback_prefixes_account_scope(strategy_module_factory, monkeypatch):
    strategy_module = strategy_module_factory(
        ACCOUNT_GROUP="live-u00000003",
        IB_ACCOUNT_GROUP_CONFIG_JSON=(
            '{"groups":{"live-u00000003":{"ib_gateway_instance_name":"127.0.0.1",'
            '"ib_gateway_mode":"live","ib_client_id":1,"account_ids":["U00000003"]}}}'
        ),
        RUNTIME_TARGET_JSON=json.dumps(
            {
                "platform_id": "ibkr",
                "strategy_profile": "global_etf_rotation",
                "dry_run_only": False,
                "execution_mode": "live",
                "account_selector": ["U00000003"],
                "account_scope": "live-u00000003",
            },
            separators=(",", ":"),
        ),
    )
    sent_payloads = []

    class FakeResponse:
        status_code = 200
        text = "ok"

    def fake_post(_url, *, json, timeout):
        sent_payloads.append((json, timeout))
        return FakeResponse()

    monkeypatch.setattr(strategy_module, "_handle_request", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(strategy_module, "TG_TOKEN", "token-1")
    monkeypatch.setattr(strategy_module, "TG_CHAT_ID", "chat-1")
    monkeypatch.setattr(strategy_module.requests, "post", fake_post)

    with strategy_module.app.test_request_context("/run", method="POST"):
        body, status = strategy_module.handle_request()

    assert status == 500
    assert body == "Error"
    assert sent_payloads[0][0]["text"].startswith("[U00000003] ⚠️ IBKR strategy run failed")


def test_handle_reconciliation_persists_and_logs_only_redacted_failure_fields(
    strategy_module,
    monkeypatch,
    capsys,
):
    marker = "gateway.example.internal:4999 client_id=72 account=demo-account /private/config.json"
    observed = {"events": []}
    raw_report = {
        "schema_version": "runtime_report.v1",
        "platform": "ibkr",
        "deploy_target": "cloud_run",
        "service_name": "private-service",
        "strategy_profile": "global_etf_rotation",
        "runtime_target": {"account_selector": ["demo-account"]},
        "account_scope": "demo-account",
        "account_group": "demo-account",
        "project_id": "private-project",
        "instance_name": marker,
        "account_ids": ["demo-account"],
        "run_id": "run-001",
        "run_source": "cloud_run",
        "status": "started",
        "dry_run": True,
        "started_at": "2026-09-04T00:00:00Z",
        "finished_at": None,
        "summary": {},
        "diagnostics": {"ib_gateway_host": marker},
        "artifacts": {"strategy_config_path": marker},
        "errors": [],
    }

    monkeypatch.setattr(strategy_module, "build_request_log_context", lambda: types.SimpleNamespace(run_id="run-001"))
    monkeypatch.setattr(strategy_module, "build_execution_report", lambda *_args, **_kwargs: raw_report)
    monkeypatch.setattr(
        strategy_module,
        "connect_ib",
        lambda **_kwargs: (_ for _ in ()).throw(
            strategy_module.IBKRGatewayUnavailableError(marker)
        ),
    )
    monkeypatch.setattr(
        strategy_module,
        "log_runtime_event",
        lambda _context, event, **fields: observed["events"].append((event, fields)),
    )
    def persist_report(report, **_kwargs):
        observed["report"] = report
        return "gs://private-reports/reconciliation.json"

    monkeypatch.setattr(strategy_module, "persist_execution_report", persist_report)

    with strategy_module.app.test_request_context(
        "/reconcile",
        method="POST",
        headers={
            "X-QSL-Reconciliation-Request-Id": "853a2e08-9396-4fe8-89ee-59fb17e40a1d",
            "X-CloudScheduler-JobName": "ibkr-reconcile-example-001",
        },
    ):
        body, status = strategy_module.handle_reconciliation()

    assert (body, status) == ("Error", 503)
    assert observed["report"]["errors"] == [
        {
            "stage": "broker_reconciliation",
            "error_type": "IBKRGatewayUnavailableError",
            "failure_category": "broker_reconciliation",
        }
    ]
    assert observed["report"]["diagnostics"]["reconciliation_request_id"] == (
        "853a2e08-9396-4fe8-89ee-59fb17e40a1d"
    )
    failed_event = observed["events"][-1]
    assert failed_event[0] == "broker_reconciliation_failed"
    assert "error_message" not in failed_event[1]
    serialized = json.dumps(observed, sort_keys=True)
    assert marker not in serialized
    assert "demo-account" not in serialized
    output = capsys.readouterr().out
    assert marker not in output
    assert output == (
        "execution_report gs://private-reports/reconciliation.json\n"
        "reconciliation_receipt_ready "
        "scheduler_job_sha256="
        + hashlib.sha256(
            b"ibkr-reconcile-example-001"
        ).hexdigest()
        + " report_uri=gs://private-reports/reconciliation.json\n"
    )


def test_initial_facts_use_only_configured_private_report_destination(strategy_module, monkeypatch):
    from google.cloud import storage
    saved = []
    blob = types.SimpleNamespace(generation="123", upload_from_string=lambda body, **kwargs: saved.append((body, kwargs)))
    monkeypatch.setattr(storage, "Client", lambda: types.SimpleNamespace(bucket=lambda _name: types.SimpleNamespace(blob=lambda _name: blob)), raising=False)
    adapters = types.SimpleNamespace(
        report_gcs_prefix_uri="gs://synthetic-private",
        persist_execution_report=lambda report: saved.append(report) or "gs://synthetic-private/report",
    )
    monkeypatch.setattr(strategy_module, "build_composer", lambda **_kw: types.SimpleNamespace(
        build_reporting_adapters=lambda: adapters,
    ))
    private = {"facts": {"synthetic": "display-only"}, "facts_sha256": "a" * 64}
    adapters.report_gcs_prefix_uri = "gs://synthetic-private/reports"
    report = {"diagnostics": {"initial_enrollment_private": private,
                              "reconciliation_request_id": "853a2e08-9396-4fe8-89ee-59fb17e40a1d"}, "errors": []}
    assert strategy_module.persist_reconciliation_report(report).endswith("#123")
    assert json.loads(saved[0][0])["diagnostics"]["initial_enrollment_private"] == private
    assert saved[0][1]["if_generation_match"] == 0 and saved[0][1]["retry"] is None
    adapters.report_gcs_prefix_uri = None
    with pytest.raises(RuntimeError, match="private report destination"):
        strategy_module.persist_reconciliation_report(report)
    assert len(saved) == 1


def test_initial_reconciliation_returns_no_private_facts_or_digests(strategy_module, monkeypatch, capsys):
    sentinel = "synthetic-private-facts-or-digest"
    logs, saved = [], []
    observations = types.SimpleNamespace(account_identity_match=True)
    candidate = types.SimpleNamespace(evidence=types.SimpleNamespace(observed_at=datetime.now(timezone.utc)),
        execution_ledger_records_count=0, initial_ledger_truncated=False, permits_active_lkg=False,
        recovery_blockers=(), expected_digests_configured=False,
        to_safe_dict=lambda: {"synthetic_digest": sentinel})
    monkeypatch.setattr(strategy_module, "RUNTIME_SETTINGS", types.SimpleNamespace(runtime_target=types.SimpleNamespace(platform_id="ibkr")))
    monkeypatch.setattr(strategy_module, "build_request_log_context", lambda: types.SimpleNamespace())
    monkeypatch.setattr(strategy_module, "build_execution_report", lambda *_a, **_kw: {"diagnostics": {}, "summary": {}, "errors": []})
    monkeypatch.setattr(strategy_module, "connect_ib", lambda **_kw: types.SimpleNamespace(disconnect=lambda: None))
    monkeypatch.setattr(strategy_module, "collect_read_only_reconciliation_observations", lambda *_a, **_kw: observations)
    monkeypatch.setattr(strategy_module, "build_reconciliation_candidate", lambda **_kw: candidate)
    monkeypatch.setattr(strategy_module, "finalize_runtime_report", lambda report, **kw: report["diagnostics"].update(kw["diagnostics"]))
    monkeypatch.setattr(strategy_module, "log_runtime_event", lambda *_a, **kw: logs.append(kw))
    monkeypatch.setattr(strategy_module, "persist_reconciliation_report", lambda report: saved.append(report) or "gs://synthetic-private/report#1")
    monkeypatch.setattr(http_routes, "build_initial_enrollment_facts", lambda *_a, **_kw: ({"value": sentinel}, "a" * 64))
    monkeypatch.setattr(http_routes, "reconciliation_log_comparison", lambda _candidate: ("not_compared", [], {}))
    with strategy_module.app.test_request_context("/reconcile", method="POST", headers={
            "X-CloudScheduler-JobName": "ibkr-reconcile-synthetic-1-1", "X-QSL-Initial-Enrollment": "v1"}):
        body, status, _headers = strategy_module.handle_reconciliation()
    assert status == 200 and json.loads(body) == {"status": "observed", "no_order": True}
    assert sentinel not in body and sentinel not in json.dumps(logs) and sentinel not in capsys.readouterr().out
    assert saved[0]["diagnostics"]["initial_enrollment_private"]["facts"]["value"] == sentinel


def test_handle_reconciliation_hides_disconnect_and_persistence_error_details(
    strategy_module,
    monkeypatch,
    capsys,
):
    marker = "gateway.example.internal:4999 client_id=72 account=demo-account /private/config.json"

    class FakeIB:
        def disconnect(self):
            raise RuntimeError(marker)

    monkeypatch.setattr(strategy_module, "build_request_log_context", lambda: types.SimpleNamespace(run_id="run-001"))
    monkeypatch.setattr(
        strategy_module,
        "build_execution_report",
        lambda *_args, **_kwargs: {
            "schema_version": "runtime_report.v1",
            "platform": "ibkr",
            "deploy_target": "cloud_run",
            "strategy_profile": "global_etf_rotation",
            "run_id": "run-001",
            "run_source": "cloud_run",
            "status": "started",
            "started_at": "2026-09-04T00:00:00Z",
            "summary": {},
            "diagnostics": {},
            "artifacts": {},
            "errors": [],
        },
    )
    monkeypatch.setattr(strategy_module, "connect_ib", lambda **_kwargs: FakeIB())
    monkeypatch.setattr(
        strategy_module,
        "collect_read_only_reconciliation_observations",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            strategy_module.IBKRReconciliationReadError(marker)
        ),
    )
    monkeypatch.setattr(strategy_module, "log_runtime_event", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        strategy_module,
        "persist_execution_report",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError(marker)),
    )

    with strategy_module.app.test_request_context(
        "/reconcile",
        method="POST",
        headers={
            "X-CloudScheduler-JobName": "projects/example/locations/example/jobs/reconcile-001",
        },
    ):
        body, status = strategy_module.handle_reconciliation()

    assert (body, status) == ("Error", 503)
    output = capsys.readouterr().out
    assert marker not in output
    assert "failed to disconnect IBKR reconciliation client (error_type=RuntimeError)" in output
    assert "failed to persist reconciliation report (error_type=RuntimeError)" in output


def test_handle_reconciliation_rejects_missing_scheduler_identity_before_broker_connection(
    strategy_module,
    monkeypatch,
):
    broker_connection_attempts = []

    monkeypatch.setattr(
        strategy_module,
        "connect_ib",
        lambda **_kwargs: broker_connection_attempts.append(_kwargs),
    )

    with strategy_module.app.test_request_context("/reconcile", method="POST"):
        body, response_code = strategy_module.handle_reconciliation()

    assert (body, response_code) == ("Error", 400)
    assert broker_connection_attempts == []


def test_live_permission_probe_is_single_attempt_and_never_runs_strategy(strategy_module, monkeypatch):
    observed = {"attempts": None, "disconnects": 0, "validations": 0}
    logger = logging.getLogger("test-ibkr-permission-probe")
    wrapper = types.SimpleNamespace(_logger=logger)

    @dataclass
    class FakeAdapters:
        connect_attempts: int = 3

        def connect_ib(self, **kwargs):
            observed["attempts"] = self.connect_attempts
            assert kwargs == {
                "validate_trading_permissions": False,
                "redact_connection_diagnostics": True,
            }
            return types.SimpleNamespace(
                wrapper=wrapper,
                disconnect=lambda: observed.__setitem__("disconnects", 1),
            )

        def validate_trading_permissions(self, _ib):
            observed["validations"] += 1
            assert wrapper._logger is not logger

    monkeypatch.setattr(strategy_module, "RUNTIME_SETTINGS", types.SimpleNamespace(
        runtime_target=types.SimpleNamespace(execution_mode="live"),
        runtime_target_enabled=False,
        dry_run_only=False,
        ib_gateway_mode="live",
    ))
    monkeypatch.setattr(strategy_module, "ACCOUNT_IDS", ("U00000003",))
    monkeypatch.setattr(strategy_module, "require_gateway_execution_backend", lambda: None)
    monkeypatch.setattr(strategy_module, "build_broker_adapters", lambda: FakeAdapters())
    monkeypatch.setattr(http_routes, "_claim_permission_probe", lambda _sha: True)
    monkeypatch.setattr(strategy_module, "run_strategy_core", lambda **_kwargs: pytest.fail("strategy must not run"))

    response = strategy_module.app.test_client().post(
        "/live-permission-probe",
        headers=permission_probe_headers(),
    )

    assert response.status_code == 200
    assert response.json == {"what_if_access_verified": True}
    assert observed == {"attempts": 1, "disconnects": 1, "validations": 1}
    assert wrapper._logger is logger


def test_live_permission_probe_requires_disabled_target_and_scheduler_identity(strategy_module, monkeypatch):
    monkeypatch.setattr(strategy_module, "build_broker_adapters", lambda: pytest.fail("must not connect"))
    monkeypatch.setattr(http_routes, "_claim_permission_probe", lambda _sha: pytest.fail("must not claim"))
    monkeypatch.setattr(strategy_module, "RUNTIME_SETTINGS", types.SimpleNamespace(
        runtime_target=types.SimpleNamespace(execution_mode="live"),
        runtime_target_enabled=True,
        dry_run_only=False,
        ib_gateway_mode="live",
    ))
    monkeypatch.setattr(strategy_module, "ACCOUNT_IDS", ("U00000003",))

    client = strategy_module.app.test_client()
    assert client.post("/live-permission-probe").status_code == 400
    assert client.post(
        "/live-permission-probe",
        headers={
            "X-CloudScheduler-JobName": "ibkr-permission-probe-123",
            "X-QSL-Permission-Probe-Expires-At": "2020-01-01T00:00:00Z",
        },
    ).status_code == 409
    assert client.post(
        "/live-permission-probe",
        headers=permission_probe_headers(),
    ).status_code == 409


def test_live_permission_probe_duplicate_claim_cannot_reopen_gateway(strategy_module, monkeypatch):
    monkeypatch.setattr(strategy_module, "RUNTIME_SETTINGS", types.SimpleNamespace(
        runtime_target=types.SimpleNamespace(execution_mode="live"),
        runtime_target_enabled=False,
        dry_run_only=False,
        ib_gateway_mode="live",
    ))
    monkeypatch.setattr(strategy_module, "ACCOUNT_IDS", ("U00000003",))
    monkeypatch.setattr(strategy_module, "require_gateway_execution_backend", lambda: None)
    monkeypatch.setattr(http_routes, "_claim_permission_probe", lambda _sha: False)
    monkeypatch.setattr(strategy_module, "build_broker_adapters", lambda: pytest.fail("must not connect"))

    response = strategy_module.app.test_client().post(
        "/live-permission-probe",
        headers=permission_probe_headers(),
    )
    assert response.status_code == 409


def test_live_permission_probe_disconnect_failure_cannot_report_success(strategy_module, monkeypatch, capsys):
    @dataclass
    class FakeAdapters:
        connect_attempts: int = 3

        def connect_ib(self, **_kwargs):
            return types.SimpleNamespace(
                wrapper=types.SimpleNamespace(_logger=logging.getLogger("test-permission-disconnect")),
                disconnect=lambda: (_ for _ in ()).throw(RuntimeError("private-detail")),
            )

        def validate_trading_permissions(self, _ib):
            return None

    monkeypatch.setattr(strategy_module, "RUNTIME_SETTINGS", types.SimpleNamespace(
        runtime_target=types.SimpleNamespace(execution_mode="live"),
        runtime_target_enabled=False,
        dry_run_only=False,
        ib_gateway_mode="live",
    ))
    monkeypatch.setattr(strategy_module, "ACCOUNT_IDS", ("U00000003",))
    monkeypatch.setattr(strategy_module, "require_gateway_execution_backend", lambda: None)
    monkeypatch.setattr(http_routes, "_claim_permission_probe", lambda _sha: True)
    monkeypatch.setattr(strategy_module, "build_broker_adapters", lambda: FakeAdapters())

    response = strategy_module.app.test_client().post(
        "/live-permission-probe",
        headers=permission_probe_headers(),
    )
    assert response.status_code == 503
    output = capsys.readouterr().out
    assert "ibkr_live_permission_probe_completed" not in output
    assert "private-detail" not in output


@pytest.mark.parametrize(
    ("scheduler_identity", "reason"),
    [
        (None, "missing_scheduler_identity"),
        ("", "invalid_scheduler_identity"),
        ("private-invalid-header-value", "invalid_scheduler_identity"),
    ],
)
def test_reconciliation_rejection_reports_only_safe_reason(
    strategy_module, monkeypatch, capsys, scheduler_identity, reason,
):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("rejected request must not read broker or persist report")

    for name in ("connect_ib", "build_execution_report", "persist_reconciliation_report"):
        monkeypatch.setattr(strategy_module, name, forbidden)
    headers = {} if scheduler_identity is None else {"X-CloudScheduler-JobName": scheduler_identity}
    capsys.readouterr()
    response = strategy_module.app.test_client().post("/reconcile", headers=headers)

    assert response.status_code == 400
    assert response.get_data(as_text=True) == "Error"
    output = capsys.readouterr()
    assert json.loads(output.out) == {
        "event": "broker_reconciliation_rejected",
        "reason": reason,
    }
    assert output.err == ""



def test_run_strategy_core_passes_fixed_plugin_attention_without_changing_runtime_result(strategy_module, monkeypatch):
    observed = {}
    result_marker = object()
    composer = types.SimpleNamespace(
        build_rebalance_runtime=lambda **kwargs: observed.setdefault("runtime_args", kwargs),
        build_rebalance_config=lambda **kwargs: observed.setdefault("config_args", kwargs),
    )
    monkeypatch.setattr(strategy_module, "PAPER_LIQUIDATE_ONLY", False)
    monkeypatch.setattr(strategy_module, "build_composer", lambda **_kwargs: composer)
    monkeypatch.setattr(strategy_module, "build_extra_notification_lines", lambda *_args, **_kwargs: ("localized detail",))
    monkeypatch.setattr(strategy_module, "run_rebalance_cycle", lambda **_kwargs: result_marker)

    assert strategy_module.run_strategy_core(strategy_plugin_error="synthetic_error") is result_marker
    assert observed["config_args"]["notification_attention_reason_codes"] == ("strategy_plugin_error",)
    assert observed["config_args"]["extra_notification_lines"] == ("localized detail",)
    observed.clear()
    assert strategy_module.run_strategy_core() is result_marker
    assert observed["config_args"]["notification_attention_reason_codes"] == ()


def test_handle_request_enforces_console_pause_and_attaches_diagnostics(strategy_module, monkeypatch):
    from interactive_brokers_platform import http_routes
    from interactive_brokers_platform.application import runtime_control_client

    paused = runtime_control_client.RuntimeControlDecision(
        configured=True,
        ok=True,
        found=True,
        observation_role="paused",
        execution_mode="paused",
        strategy_profile="core_portfolio",
        trading_enabled=False,
        risk_tier=None,
        revision=9,
        reason="control_plane_paused",
    )
    captured = {}

    def fake_fetch(*, platform, account, **_kwargs):
        captured["platform"] = platform
        captured["account"] = account
        return paused

    def fake_build_report(log_context, dry_run_only_override=None):
        captured["dry_run_only_override"] = dry_run_only_override
        return {"diagnostics": {}, "summary": {}}

    monkeypatch.setattr(runtime_control_client, "fetch_runtime_control_config", fake_fetch)
    monkeypatch.setattr(strategy_module, "ACCOUNT_GROUP", "example-ibkr-group")
    monkeypatch.setattr(strategy_module, "build_execution_report", fake_build_report)
    monkeypatch.setattr(strategy_module, "is_market_open_now", lambda **_kwargs: False)
    monkeypatch.setattr(strategy_module, "finalize_runtime_report", lambda *args, **kwargs: None)
    monkeypatch.setattr(strategy_module, "load_strategy_plugin_signals", lambda: ({}, None))
    monkeypatch.setattr(strategy_module, "attach_strategy_plugin_report", lambda *args, **kwargs: None)

    reports = []
    with strategy_module.app.test_request_context("/run", method="POST"):
        body, status = http_routes._handle_request(dry_run_only_override=False, report_collector=reports)

    assert status == 200
    assert captured["platform"] == "ibkr"
    assert captured["account"] == "example-ibkr-group"
    assert captured["dry_run_only_override"] is True
    assert reports[0]["diagnostics"]["runtime_control"]["reason"] == "control_plane_paused"
    assert reports[0]["diagnostics"]["runtime_control"]["trading_enabled"] is False
