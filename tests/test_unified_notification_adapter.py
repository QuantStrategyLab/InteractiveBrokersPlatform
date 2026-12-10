"""Offline producer/marker/entrypoint integration; every IO dependency is fake."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from interactive_brokers_platform.notifications import unified_adapter as adapter
from quant_platform_kit.notifications.unified_contract import NotificationEvent, CandidatePersistenceError
from interactive_brokers_platform.notifications.events import NotificationPublisher, RenderedNotification
from scripts.project_digest_candidates import project_notification_events

NOW = datetime(2026, 10, 16, 20, 0, tzinfo=timezone.utc)
TARGET = {"platform_id": "ibkr", "strategy_profile": "synthetic_strategy", "service_name": "synthetic-service",
          "account_scope": "synthetic-scope", "account_selector": ["synthetic-selector"],
          "deployment_selector": "synthetic-slot", "dry_run_only": False}


class StateStore:
    def __init__(self, backing=None):
        self.backing = {} if backing is None else backing
    def read(self, key):
        return deepcopy(self.backing.get(key, (None, None)))
    def compare_and_set(self, key, version, value):
        current, _ = self.read(key)
        if current != version:
            return False
        self.backing[key] = ((version or 0) + 1, deepcopy(value))
        return True


class CandidateStore:
    def __init__(self):
        self.rows = {}
        self.writes = []
        self.ack = True
    def publish(self, key, revision, payload):
        self.writes.append((key, revision, deepcopy(payload)))
        if self.ack:
            current = self.rows.get(key, (0, None))
            if revision >= current[0]:
                self.rows[key] = (revision, deepcopy(payload))
        return self.ack


@pytest.fixture
def routing(monkeypatch):
    monkeypatch.setenv(adapter.FLAG, "true")
    monkeypatch.setenv("QSL_ROUTINE_NOTIFICATION_MODE", "immediate")
    monkeypatch.delenv("QSL_DIGEST_ROUTINE_ORDERS", raising=False)
    monkeypatch.setenv("RUNTIME_TARGET_JSON", json.dumps(TARGET))
    monkeypatch.setenv("DIGEST_OPAQUE_ACCOUNT_UID", "synthetic-account")
    monkeypatch.setenv("DIGEST_TARGET_ID", "synthetic-target")
    monkeypatch.setenv("DIGEST_STORE_TARGET", "synthetic-slot")
    state, candidates = StateStore(), CandidateStore()
    monkeypatch.setattr(adapter, "_state_store", lambda env=None: StateStore(state.backing))
    monkeypatch.setattr(adapter, "GCSCandidateStore", lambda *a, **kw: candidates)
    return state, candidates


def report(run="source-run", **kwargs):
    return {"run_id": run, "started_at": NOW.isoformat(), "dry_run": False, "runtime_target": deepcopy(TARGET), **kwargs}


def event(kind="routine_cycle", run="source-run", **kwargs):
    return NotificationEvent(kind, NOW, platform_id="ibkr", opaque_account_uid="synthetic-account",
                             target_id="synthetic-target", strategy_profile="synthetic_strategy",
                             source_run_id=run, incident_reason=kind, **kwargs)


def cycle(execution, *, source=None):
    sends = []
    publisher = NotificationPublisher(log_message=lambda _: None, send_message=lambda text: sends.append(text) or True)
    result = adapter.with_run(source or report(), adapter.publish_cycle, publisher,
        notification=RenderedNotification("details", "compact"), execution=deepcopy(execution))
    return result, sends


@pytest.mark.parametrize("flags", [["risk_gate:passed"], ("risk_gate:passed",)])
def test_approved_gate_marker_is_routine_notification_evidence(routing, flags):
    execution = {"execution_status": "no_op", "no_op_reason": "target_diff_below_threshold",
                 "risk_gate": "APPROVE", "risk_flags": flags,
                 "orders_submitted": [], "orders_pending": [], "orders_filled": []}
    original = deepcopy(execution)
    assert adapter._kind(execution) == "routine_cycle"
    result, sends = cycle(execution)
    assert result and not sends
    assert execution == original
    payload = next(iter(routing[1].rows.values()))[1]
    assert {event["event_kind"] for row in payload["runs"] for event in row["notification_events"]} == {"routine_cycle"}


@pytest.mark.parametrize("extra", [
    {"risk_gate": "BLOCK"},
    {"risk_gate": None},
    {"risk_flags": "risk_gate:passed"},
    {"risk_flags": ["risk_gate:passed", "synthetic_warning"]},
    {"risk_flags": ["unknown_flag"]},
    {"account_new_risk_buy_blocked": True},
    {"small_account_buy_blocked": True},
    {"execution_blocked_reason": "synthetic_restriction"},
    {"error": "synthetic_failure"},
    {"orders_pending": [{"status": "PendingSubmit"}]},
])
def test_approval_marker_never_clears_other_attention(routing, extra):
    execution = {"execution_status": "no_op", "no_op_reason": "target_diff_below_threshold",
                 "risk_gate": "APPROVE", "risk_flags": ["risk_gate:passed"], **extra}
    original = deepcopy(execution)
    assert adapter._kind(execution) != "routine_cycle"
    assert execution == original


@pytest.mark.parametrize("flag", [None, "", "false", "1", "yes", "typo", False])
def test_unset_empty_invalid_flags_delegate_without_writes(monkeypatch, flag):
    env = {} if flag is None else {adapter.FLAG: flag}
    assert not adapter.enabled(env)
    assert adapter.effective_mode(env) == "immediate"
    assert adapter.effective_mode({**env, "QSL_ROUTINE_NOTIFICATION_MODE": "daily_digest"}) == "daily_digest"


def test_routine_persists_before_deferral_and_exports_unique_runs(routing):
    state, candidates = routing
    summary = {"execution_status": "completed", "orders_submitted": [], "orders_filled": [], "orders_pending": [],
               "orders_partially_filled": [], "option_orders_filled": [], "option_orders_pending": [],
               "option_orders_partially_filled": []}
    assert cycle(summary)[1] == []
    assert cycle(summary)[1] == []
    assert cycle(summary, source=report("second-run"))[1] == []
    rows = next(iter(candidates.rows.values()))[1]["runs"]
    assert {row["source_run_id"] for row in rows} == {"source-run", "second-run"}
    assert len(rows) == 2
    for row in rows:
        assert (row["cycle_count"], row["order_count"], row["fill_count"]) == (1, 0, 0)
        assert row["actually_ran"] is True
        assert {event["source_run_id"] for event in row["notification_events"]} == {row["source_run_id"]}
    assert len([v for _, v in state.backing.values() if "events" in v][0]["events"]) == 2


@pytest.mark.parametrize("locale,notice", [("zh", "汇总候选写入未确认"), ("en", "Digest candidate write unconfirmed")])
def test_failed_candidate_sends_only_persistence_error(routing, monkeypatch, locale, notice):
    routing[1].ack = False
    monkeypatch.setenv("NOTIFY_LANG", locale)
    result, sent = cycle({"execution_status": "no_op", "orders_submitted": []})
    assert result is False and notice in sent[0]
    assert "compact" not in sent[0]


@pytest.mark.parametrize("kind,summary", [
    ("auth_failure", {"auth_expired": True}),
    ("real_error", {"execution_status": "error", "errors": ["synthetic_failure"]}),
    ("order_status_unknown", {"execution_status": "pending_reconciliation", "orders_pending": [{"status": "pending"}]}),
    ("blocked_run", {"execution_status": "blocked", "no_op_reason": "strategy_risk_rejected"}),
])
def test_urgent_events_dedupe_across_runs_and_recovery_allows_new_alert(routing, kind, summary):
    assert adapter._kind(summary) == kind
    assert cycle(summary)[1] == ["compact"]
    assert cycle(summary, source=report("second-run"))[1] == []
    recovery = report("recovered", started_at=(NOW + timedelta(minutes=1)).isoformat())
    assert cycle({"execution_status": "completed", "orders_submitted": []}, source=recovery)[1] == []
    assert cycle(summary, source=report("worse-again", started_at=(NOW + timedelta(minutes=2)).isoformat()))[1] == ["compact"]


def test_real_order_and_fill_counts_are_deferred_and_unknown_is_preserved(routing):
    order = {"status": "filled", "broker_order_id": "synthetic-order", "symbol": "AAA"}
    summary = {"execution_status": "completed", "orders_submitted": [], "orders_filled": [order],
               "orders_pending": [], "orders_partially_filled": [], "option_orders_filled": [],
               "option_orders_pending": [], "option_orders_partially_filled": []}
    assert cycle(summary)[1] == []
    row = next(iter(routing[1].rows.values()))[1]["runs"][0]
    assert row["order_count"] == 1 and row["fill_count"] is None
    assert cycle(summary)[1] == []
    assert next(iter(routing[1].rows.values()))[1]["runs"][0]["order_count"] == 1


def test_dry_run_is_candidate_coverage_without_real_order_or_fill_counts(routing):
    summary = {"execution_status": "dry_run_completed", "orders_submitted": [{"status": "dry_run"}]}
    assert cycle(summary, source=report(dry_run=True))[1] == []
    row = next(iter(routing[1].rows.values()))[1]["runs"][0]
    assert row["execution_mode"] == "dry_run"
    assert row["order_count"] is None and row["fill_count"] is None


def test_marker_uncertain_ack_is_never_fabricated_or_retried(routing):
    state = routing[0]
    calls = []
    source = event("real_error")
    assert adapter.send_incident(source, lambda: calls.append(1) or True, family="cycle", store=state)
    marker = next(v for _, v in state.backing.values() if "delivery_status" in v)
    assert marker["delivery_status"] == "uncertain" and marker["receipt_id"] is None
    assert adapter.send_incident(replace(source, source_run_id="new-run"), lambda: calls.append(2) or True, family="cycle", store=StateStore(state.backing))
    assert calls == [1]


def test_unique_transport_receipt_is_the_only_delivered_marker(routing):
    state = routing[0]
    assert adapter.immediate_incident(event("real_error"), lambda: {"acknowledged": True, "receipt_id": "synthetic-receipt"}, store=state)
    marker = next(v for _, v in state.backing.values() if "delivery_status" in v)
    assert marker["delivery_status"] == "delivered" and marker["receipt_id"] == "synthetic-receipt"


def test_marker_read_error_never_falls_back_to_untracked_send(routing, monkeypatch):
    class Broken:
        def read(self, key):
            raise OSError("unavailable")
    monkeypatch.setattr(adapter, "_state_store", lambda env=None: Broken())
    assert cycle({"execution_status": "error"}) == (False, [])


def test_unknown_identity_keeps_routine_visible_without_zero_counts(routing, monkeypatch):
    monkeypatch.delenv("DIGEST_OPAQUE_ACCOUNT_UID")
    result, sends = cycle({"execution_status": "no_op"})
    assert result is False and len(sends) == 1
    assert "compact" not in sends[0]
    assert routing[1].rows == {}


def test_different_accounts_and_targets_never_share_incidents(routing):
    state = routing[0]
    calls = []
    source = event("auth_failure")
    for account, target in [("a", "one"), ("b", "one"), ("a", "two")]:
        adapter.send_incident(replace(source, opaque_account_uid=account, target_id=target), lambda: calls.append(1) or True,
                              family="cycle", store=state)
    assert len(calls) == 3


def test_stale_recovery_is_rejected_and_does_not_reopen_a_claim(routing):
    state = routing[0]
    source = event("real_error")
    adapter.send_incident(source, lambda: True, family="cycle", store=state)
    with pytest.raises(RuntimeError, match="observation_stale"):
        adapter.recover_incidents(replace(source, occurred_at=NOW - timedelta(seconds=1)), family="cycle", store=state)
    calls = []
    adapter.send_incident(source, lambda: calls.append(1) or True, family="cycle", store=state)
    assert calls == []


def test_same_run_monitor_and_cycle_are_one_run_conflicts_stay_unknown(routing):
    candidates = routing[1]
    original = event(order_count=1, fill_count=None).to_candidate()
    assert adapter.persist_candidate(original)
    monitored = event("healthy_heartbeat", order_count=1, fill_count=None).to_candidate()
    assert adapter.persist_candidate(monitored)
    row = next(iter(candidates.rows.values()))[1]["runs"][0]
    assert row["cycle_count"] == 1 and row["order_count"] == 1 and row["fill_count"] is None
    assert adapter.persist_candidate({**original, "order_count": 2})
    row = next(iter(candidates.rows.values()))[1]["runs"][0]
    assert row["order_count"] is None and row["status"] == "alert"


def test_new_risk_severity_and_proven_recovery_are_persistent(routing):
    calls = []
    def publish():
        calls.append(1)
        return {"sent": 1, "skipped": 0, "failed": 0}
    def observe(level, recovery=False):
        decision = SimpleNamespace(level=SimpleNamespace(value=level))
        return adapter.with_run(report(), adapter.publish_risk_attention, decision, publish,
                                profile=TARGET["strategy_profile"], reasons=("synthetic_guard",), recovery_proven=recovery)
    assert observe("action")["sent"] == 1
    assert observe("action")["skipped"] == 1
    assert observe("halt")["sent"] == 1
    observe("ok")
    assert observe("halt")["skipped"] == 1
    observe("ok", recovery=True)
    assert observe("action")["sent"] == 1
    assert calls == [1, 1, 1]


def test_half_open_sgt_window_and_same_run_deduplication(routing):
    source = event()
    before = replace(source, occurred_at=datetime.fromisoformat("2026-10-17T05:59:59+08:00"))
    cutoff = replace(source, occurred_at=datetime.fromisoformat("2026-10-17T06:00:00+08:00"), source_run_id="next-window")
    assert before.to_candidate()["business_day"] == "2026-10-16"
    assert cutoff.to_candidate()["business_day"] == "2026-10-17"
    for item in (before, cutoff):
        adapter.persist_candidate(item.to_candidate())
    assert len(routing[1].rows) == 2


@pytest.mark.parametrize("case", ["heartbeat", "no_order", "filled", "pending", "error"])
def test_opted_in_cycle_keeps_all_broker_and_persistence_calls(routing, monkeypatch, case):
    from tests.test_notif_consolidation_equivalence import capture_cycle
    baseline = json.loads((__import__("pathlib").Path(__file__).parent / "fixtures/notif_main_2f16cb9.json").read_text())
    observed = adapter.with_run(report(), capture_cycle, monkeypatch, case, "en")
    def keep(data):
        return [call for call in data["calls"] if call[0] != "send"]
    expected = baseline[f"cycle:{case}:en"]
    for call in expected["calls"]:
        if call[0] == "execute":
            call[-1]["account_execution_session"] = None
            call[3]["account_equity_usd"] = None
    assert keep(observed) == keep(expected)
    assert observed["result"] == baseline[f"cycle:{case}:en"]["result"]


def test_candidate_failure_is_one_persistent_incident_and_recovers(routing):
    summary = {"execution_status": "no_op", "orders_submitted": []}
    routing[1].ack = False
    assert len(cycle(summary)[1]) == 1
    assert cycle(summary, source=report("another-run"))[1] == []
    routing[1].ack = True
    assert cycle(summary, source=report("healthy", started_at=(NOW + timedelta(minutes=1)).isoformat()))[1] == []
    routing[1].ack = False
    assert len(cycle(summary, source=report("failed-again", started_at=(NOW + timedelta(minutes=2)).isoformat()))[1]) == 1


def test_binding_mismatch_does_not_fall_back_to_another_accounts_aliases(routing, monkeypatch):
    monkeypatch.setenv("IBKR_DIGEST_OPAQUE_ACCOUNT_UID", "other-account")
    monkeypatch.setenv("IBKR_DIGEST_TARGET_ID", "other-target")
    identity, _ = adapter._identity({**TARGET, "account_selector": ["different-selector"]})
    assert identity["opaque_account_uid"] is None and identity["target_id"] is None


def test_new_risk_caller_preserves_its_admission_and_uses_durable_dedupe(routing):
    from interactive_brokers_platform.application.account_new_risk_gate_support import maybe_publish_attention_for_admission
    from quant_platform_kit.risk.account_new_risk_gate import NewRiskAdmissionResult, NewRiskDisposition
    admission = NewRiskAdmissionResult(NewRiskDisposition.NEW_RISK_PROHIBITED, ("EQUITY_UNKNOWN_FAIL_CLOSED",))
    original = deepcopy(admission)
    calls = []
    def observe(run):
        return adapter.with_run(report(run), maybe_publish_attention_for_admission, admission,
            portfolio={"strategy_profile": TARGET["strategy_profile"]},
            telegram_sender=lambda **kw: calls.append(kw) or True, log_message=lambda *a, **kw: None)
    assert observe("first")["sent"] == 1
    assert observe("second")["skipped"] == 1
    assert len(calls) == 1 and admission == original


class BlobFactory:
    def __init__(self):
        self.objects = {}
        self.uploads = []
        self.unknown = False
    def __call__(self, uri, *, client):
        factory = self
        from google.api_core.exceptions import NotFound, PreconditionFailed
        class Blob:
            generation = None
            metadata = None
            def reload(self, **kwargs):
                if uri not in factory.objects:
                    raise NotFound("missing")
                self.generation, self.metadata, _ = deepcopy(factory.objects[uri])
            def download_as_bytes(self, **kwargs):
                self.reload(**kwargs)
                return factory.objects[uri][2].encode()
            def upload_from_string(self, body, *, if_generation_match, **kwargs):
                factory.uploads.append((uri, if_generation_match, kwargs))
                current = factory.objects.get(uri, (0, None, None))[0]
                if if_generation_match != current:
                    raise PreconditionFailed("CAS rejected")
                factory.objects[uri] = (current + 1, self.metadata, body)
                if factory.unknown:
                    raise TimeoutError("write outcome unknown")
        return Blob()


def test_real_gcs_adapter_uses_atomic_generations_and_readback_only(monkeypatch):
    factory = BlobFactory()
    store = adapter.GCSMarkerStore("gs://synthetic/notification-state", client=object())
    store.blob_factory = factory
    assert store.read("key") == (None, None)
    assert store.compare_and_set("key", None, {"state": "pending"})
    assert store.read("key") == (1, {"state": "pending"})
    assert not store.compare_and_set("key", None, {"state": "duplicate"})
    cold = adapter.GCSMarkerStore("gs://synthetic/notification-state", client=object())
    cold.blob_factory = factory
    assert cold.read("key") == (1, {"state": "pending"})
    assert all(kwargs["retry"] is None for _, _, kwargs in factory.uploads)


def test_candidate_cas_refuses_cross_account_slot_and_unknown_write_is_not_retried():
    factory = BlobFactory()
    store = adapter.GCSCandidateStore("gs://synthetic/candidates", client=object())
    store.blob_factory = factory
    body = project_notification_events([{"event": event().to_candidate(), "actually_ran": True, "dry_run": False}])
    assert store.publish("ibkr/2026-10-16/slot", 1, body)
    assert store.publish("ibkr/2026-10-16/slot", 1, body)
    assert len(factory.uploads) == 1
    wrong = deepcopy(body)
    wrong["runs"][0]["target_id"] = "other-target"
    with pytest.raises(ValueError, match="identity_conflict"):
        store.publish("ibkr/2026-10-16/slot", 2, wrong)
    factory.unknown = True
    with pytest.raises(TimeoutError):
        store.publish("ibkr/2026-10-16/slot", 2, body)
    assert len(factory.uploads) == 2


def test_duplicate_observation_advances_cursor_before_recovery(routing):
    source = event("real_error")
    store = routing[0]
    adapter.send_incident(source, lambda: True, family="cycle", store=store)
    adapter.send_incident(replace(source, occurred_at=NOW + timedelta(minutes=2)), lambda: True, family="cycle", store=store)
    with pytest.raises(RuntimeError, match="observation_stale"):
        adapter.recover_incidents(replace(source, occurred_at=NOW + timedelta(minutes=1)), family="cycle", store=store)


def healthy_receipt_report():
    from quant_platform_kit.common.execution_receipts import build_execution_receipt
    payload = report(schema_version="runtime_report.v1", platform="ibkr", strategy_profile=TARGET["strategy_profile"],
                     service_name=TARGET["service_name"], status="ok", errors=[], diagnostics={},
                     finished_at=(NOW + timedelta(seconds=1)).isoformat(),
                     summary={"execution_status": "no_action", "orders_submitted_count": 0,
                              "notification_digest": {"schema_version": "qsl.notification_cycle.v1", "dry_run": False,
                                                      "routine": True, "order_count": 0, "fill_count": None}})
    payload["execution_receipt"] = build_execution_receipt(
        platform="ibkr", strategy_profile=TARGET["strategy_profile"], strategy_revision="a" * 40,
        execution_mode="paper", outcome="no_action", observed_at=NOW)
    return payload


def setup_heartbeat(monkeypatch, payload):
    from scripts import execution_report_heartbeat as heartbeat
    monkeypatch.setenv("RUNTIME_TARGET_ENABLED", "true")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_NOTIFY_ON_SUCCESS", "true")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_FAIL_WORKFLOW_ON_ALERT", "true")
    monkeypatch.setattr(heartbeat, "load_runtime_targets", lambda env: [])
    monkeypatch.setattr(heartbeat, "_hydrate_runtime_target_schedules", lambda targets, **kw: targets)
    monkeypatch.setattr(heartbeat, "_runtime_target_scheduler_skip_reason", lambda *a: None)
    monkeypatch.setattr(heartbeat, "_resolve_required_services", lambda **kw: ([], None, True))
    monkeypatch.setattr(heartbeat, "_report_globs", lambda *a: ["synthetic-reports"])
    monkeypatch.setattr(heartbeat, "_list_gcs_objects", lambda *a, **kw: [] if payload is None else [
        {"url": "gs://synthetic/reports/a.json", "metadata": {"updated": (NOW + timedelta(seconds=2)).isoformat()}},
    ])
    monkeypatch.setattr(heartbeat, "_cat_gcs_json", lambda *a, **kw: deepcopy(payload))
    sends = []
    monkeypatch.setattr(heartbeat, "_send_telegram", lambda message, **kw: sends.append(message) or True)
    return heartbeat, sends


def test_heartbeat_main_healthy_receipt_is_candidate_not_a_send(routing, monkeypatch):
    payload = healthy_receipt_report()
    heartbeat, sends = setup_heartbeat(monkeypatch, payload)
    assert heartbeat._is_accepted_report(payload)[0]
    assert heartbeat._is_quiet_report(payload, now=NOW + timedelta(minutes=1))
    assert heartbeat.main(now=NOW + timedelta(minutes=1)) == 0
    assert sends == []
    row = next(iter(routing[1].rows.values()))[1]["runs"][0]
    assert row["actually_ran"] and row["cycle_count"] == 1 and row["fill_count"] is None


@pytest.mark.parametrize("case", ["missing", "unacceptable", "pending", "auth"])
def test_heartbeat_alerts_are_immediate_and_persistent_without_changing_acceptance(routing, monkeypatch, case):
    payload = healthy_receipt_report()
    if case == "missing":
        payload.pop("execution_receipt")
    elif case == "unacceptable":
        payload["summary"].update(execution_status="blocked", no_op_reason="strategy_risk_rejected")
    elif case == "pending":
        payload["summary"].update(execution_status="pending", orders_pending_count=1)
    else:
        payload["summary"]["auth_expired"] = True
    heartbeat, sends = setup_heartbeat(monkeypatch, payload)
    acceptance = heartbeat._is_accepted_report(payload)
    exit_before = 0 if acceptance[0] else 1
    assert heartbeat.main(now=NOW + timedelta(minutes=1)) == exit_before
    assert len(sends) == 1
    assert heartbeat.main(now=NOW + timedelta(minutes=2)) == exit_before
    assert len(sends) == 1
    assert heartbeat._is_accepted_report(payload) == acceptance


def test_missing_report_is_immediate_recovery_then_new_failure_sends_again(routing, monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "synthetic-workflow")
    heartbeat, sends = setup_heartbeat(monkeypatch, None)
    assert heartbeat.main(now=NOW + timedelta(minutes=1)) == 1
    assert len(sends) == 1
    assert heartbeat.main(now=NOW + timedelta(minutes=2)) == 1
    assert len(sends) == 1
    heartbeat, healthy_sends = setup_heartbeat(monkeypatch, healthy_receipt_report())
    assert heartbeat.main(now=NOW + timedelta(minutes=3)) == 0
    assert healthy_sends == []
    heartbeat, next_sends = setup_heartbeat(monkeypatch, None)
    assert heartbeat.main(now=NOW + timedelta(minutes=4)) == 1
    assert len(next_sends) == 1
    rows = next(iter(routing[1].rows.values()))[1]["runs"]
    assert {row["source_run_id"] for row in rows} == {"source-run"}
    assert all(row["actually_ran"] is True for row in rows)


def test_daily_drill_alert_main_is_deduped_and_preserves_exit_one(routing, monkeypatch):
    from scripts import daily_dry_run_digest as drill
    monkeypatch.setenv("GITHUB_RUN_ID", "synthetic-workflow")
    monkeypatch.delenv("DRILL_DIGEST_PREVIEW", raising=False)
    target = drill.DrillTarget("Example", TARGET["strategy_profile"], TARGET["account_scope"], TARGET["service_name"], "0 1 * * *", "UTC")
    monkeypatch.setattr(drill, "_targets", lambda: [target])
    monkeypatch.setattr(drill, "_target_status", lambda *a: (NOW.date(), "synthetic failure", False))
    sends = []
    monkeypatch.setattr(drill, "_send_telegram", lambda text, **kw: sends.append(text) or True)
    assert drill.main(now=NOW) == 1
    assert drill.main(now=NOW + timedelta(minutes=1)) == 1
    assert len(sends) == 1


def test_daily_drill_real_checker_routes_healthy_dry_run_evidence(routing, monkeypatch):
    from scripts import daily_dry_run_digest as drill
    target = drill.DrillTarget("Example", TARGET["strategy_profile"], TARGET["account_scope"], TARGET["service_name"], "0 20 * * *", "UTC")
    payload = healthy_receipt_report()
    payload["dry_run"] = True
    payload["account_scope"] = target.scope
    payload["summary"]["notification_digest"]["dry_run"] = True
    monkeypatch.setattr(drill, "_targets", lambda: [target])
    monkeypatch.setattr(drill, "_service_is_drill_only", lambda _: (True, "synthetic-service-url"))
    monkeypatch.setattr(drill, "_today_reports", lambda *a: [deepcopy(payload)])
    monkeypatch.delenv("DRILL_DIGEST_PREVIEW", raising=False)
    def job(name):
        if name == target.live_job:
            return {"state": "PAUSED"}
        return {"state": "ENABLED", "schedule": target.schedule, "timeZone": target.timezone,
                "lastAttemptTime": NOW.isoformat(), "status": {},
                "httpTarget": {"uri": "synthetic-service-url/dry-run", "httpMethod": "POST",
                               "oidcToken": {"serviceAccountEmail": "synthetic-principal", "audience": "synthetic-service-url"}}}
    monkeypatch.setattr(drill, "_job", job)
    sends = []
    monkeypatch.setattr(drill, "_send_telegram", lambda text, **kw: sends.append(text) or True)
    assert drill.main(now=NOW + timedelta(minutes=1)) == 0
    assert sends == []
    row = next(iter(routing[1].rows.values()))[1]["runs"][0]
    assert row["actually_ran"] is True and row["execution_mode"] == "dry_run"
    assert row["order_count"] is None and row["fill_count"] is None


def test_archive_opt_in_bridges_existing_full_window_producer_without_double_count(routing, monkeypatch):
    import os
    from interactive_brokers_platform.notifications.digest_snapshot.digest_archive import emit
    payload = healthy_receipt_report()
    env = {**os.environ, "RUNTIME_TARGET_ENABLED": "true", "EXECUTION_REPORT_GCS_URI": "gs://synthetic/archive",
           "DIGEST_CANDIDATES_GCS_URI": "gs://synthetic/candidates"}
    def read(args):
        if args[0] == "ls":
            return [{"url": "gs://synthetic/archive/ibkr/strategy/2026-10/run.json",
                     "metadata": {"updated": NOW.isoformat()}}]
        return deepcopy(payload)
    def no_legacy_upload(*args):
        raise AssertionError("opted-in producer must use the shared durable bridge")
    for _ in range(2):
        assert emit(env, now=NOW + timedelta(hours=2, minutes=20), read=read, upload=no_legacy_upload)["uploaded"]
    row = next(iter(routing[1].rows.values()))[1]["runs"][0]
    assert row["cycle_count"] == 1 and row["order_count"] == 0 and row["fill_count"] is None


def test_no_due_heartbeat_is_silent_and_does_not_invent_a_run(routing):
    from scripts import execution_report_heartbeat as heartbeat
    heartbeat._notify_normal_heartbeat("Example", "not due", quiet_eligible=True)
    assert routing[1].rows == {} and routing[0].backing == {}


def test_one_unhealthy_monitor_does_not_page_for_a_healthy_run(routing, monkeypatch):
    from scripts import execution_report_heartbeat as heartbeat
    healthy = healthy_receipt_report()
    failed = deepcopy(healthy)
    failed["run_id"] = "other-run"
    failed["summary"]["auth_expired"] = True
    sends = []
    monkeypatch.setattr(heartbeat, "_send_telegram", lambda text, **kw: sends.append(text) or True)
    heartbeat._notify_normal_heartbeat("Example", "details", quiet_eligible=False,
                                     reports=[(healthy, True), (failed, False)], now=NOW + timedelta(minutes=1))
    assert len(sends) == 1


def test_conflicting_known_counts_from_two_event_kinds_are_an_explicit_alert(routing):
    adapter.persist_candidate(event(order_count=1).to_candidate())
    adapter.persist_candidate(event("healthy_heartbeat", order_count=2).to_candidate())
    row = next(iter(routing[1].rows.values()))[1]["runs"][0]
    assert row["status"] == "alert" and row["order_count"] is None and row["cycle_count"] == 1


def test_primary_runtime_failure_sender_is_also_deduped(routing, monkeypatch, strategy_module):
    calls = []
    monkeypatch.setattr(strategy_module, "publish_notification", lambda **kwargs: calls.append(kwargs) or True)
    # The main fixture supplies an inert target; bind the notification scope explicitly.
    monkeypatch.setenv("RUNTIME_TARGET_JSON", json.dumps(TARGET))
    for _ in range(2):
        assert strategy_module._publish_runtime_failure_notification(detailed_text="details", compact_text="compact", exc=RuntimeError("synthetic"))
    assert len(calls) == 1


def test_archive_accepts_actual_report_platform_path_and_keeps_dry_runs_separate(routing, monkeypatch):
    import os
    from interactive_brokers_platform.notifications.digest_snapshot.digest_archive import emit
    payload = healthy_receipt_report()
    payload.update(platform="interactive_brokers", dry_run=True)
    payload["summary"]["notification_digest"]["dry_run"] = True
    env = {**os.environ, "RUNTIME_TARGET_ENABLED": "true", "EXECUTION_REPORT_GCS_URI": "gs://synthetic/archive",
           "DIGEST_CANDIDATES_GCS_URI": "gs://synthetic/candidates", "RUNTIME_HEARTBEAT_REPORT_PLATFORM": "interactive_brokers"}
    def read(args):
        assert "/interactive_brokers/" in args[-1]
        if args[0] == "ls":
            return [{"url": "gs://synthetic/archive/interactive_brokers/strategy/2026-10/run.json",
                     "metadata": {"updated": NOW.isoformat()}}]
        return deepcopy(payload)
    assert emit(env, now=NOW + timedelta(hours=2, minutes=20), read=read)["uploaded"]
    row = next(iter(routing[1].rows.values()))[1]["runs"][0]
    assert row["platform_id"] == "ibkr" and row["execution_mode"] == "dry_run"
    assert row["order_count"] is None and row["fill_count"] is None


def test_cycle_preserves_signal_attention_when_config_codes_are_empty(routing, monkeypatch):
    from tests.test_notif_consolidation_equivalence import capture_cycle
    observed = adapter.with_run(report(), capture_cycle, monkeypatch, "no_order", "en",
        metadata_overrides={"notification_attention_reason_codes": ["synthetic_attention"]})
    assert len([call for call in observed["calls"] if call[0] == "send"]) == 1
    row = next(iter(routing[1].rows.values()))[1]["runs"][0]
    assert row["status"] == "alert"


@pytest.mark.parametrize("history", [{}, None, {"schema_version": "qsl.notification_incident.v1", "active": False}])
def test_versioned_incomplete_marker_history_refuses_to_send(history):
    class IncompleteStore:
        def read(self, key):
            return 7, deepcopy(history)
        def compare_and_set(self, *args):
            pytest.fail("incomplete marker history must never be overwritten")
    sends = []
    with pytest.raises(RuntimeError, match="notification_marker_history_incomplete"):
        adapter.immediate_incident(event("real_error"), lambda: sends.append("send"), store=IncompleteStore())
    assert sends == []


@pytest.mark.parametrize("outcome,status,receipt", [
    (True, "uncertain", None),
    ({"acknowledged": True}, "uncertain", None),
    ({"acknowledged": True, "receipt_id": "telegram:synthetic-message-42"}, "delivered", "telegram:synthetic-message-42"),
])
def test_delivery_requires_sender_receipt_and_uncertain_is_not_resent(outcome, status, receipt):
    store, sends = StateStore(), []
    source = event("real_error")
    def send():
        sends.append("send")
        return outcome
    assert adapter.immediate_incident(source, send, store=store)
    marker = next(value for _, value in store.backing.values())
    assert marker["delivery_status"] == status and marker["receipt_id"] == receipt
    assert adapter.immediate_incident(source, send, store=store)
    assert sends == ["send"]


def test_per_run_projection_never_copies_window_totals_or_monitor_events(routing):
    facts = [event(run="zero", order_count=0, fill_count=0),
             event("order_submitted", run="orders", order_count=2, fill_count=3,
                   order_execution_digest="a" * 64),
             event("healthy_heartbeat", run="zero", order_count=0, fill_count=0)]
    for fact in (*facts, facts[0]):
        assert adapter.persist_candidate(fact.to_candidate())
    rows = {row["source_run_id"]: row for row in next(iter(routing[1].rows.values()))[1]["runs"]}
    assert set(rows) == {"zero", "orders"}
    assert (rows["zero"]["order_count"], rows["zero"]["fill_count"]) == (0, 0)
    assert (rows["orders"]["order_count"], rows["orders"]["fill_count"]) == (2, 3)
    assert len(rows["zero"]["notification_events"]) == 2
    assert len(rows["orders"]["notification_events"]) == 1
    for run, row in rows.items():
        assert row["cycle_count"] == 1
        assert all(fact["source_run_id"] == run for fact in row["notification_events"])


def test_nonrunning_observation_is_rejected_outside_the_business_run_channel(routing):
    with pytest.raises(CandidatePersistenceError, match="business_run_required"):
        adapter.persist_candidate(event("receipt_missing", run="monitor-only").to_candidate(), actually_ran=False)
    assert routing[1].rows == {}


@pytest.mark.parametrize("field", ["order_count", "fill_count"])
def test_conflicting_same_event_counts_remain_unknown_after_later_duplicates(routing, field):
    first = event(**{field: 1}).to_candidate()
    conflicting = {**first, field: 2}
    for fact in (first, conflicting, first):
        assert adapter.persist_candidate(fact)
    row = next(iter(routing[1].rows.values()))[1]["runs"][0]
    assert row[field] is None and row["field_status"][field] == "unknown"
    assert row["status"] == "alert" and row["cycle_count"] == 1



@pytest.mark.parametrize("flag", ["false", "true"])
@pytest.mark.parametrize("locale", ["zh", "en"])
@pytest.mark.parametrize("failure", [
    {"fail_reason": "feature snapshot failed: synthetic private detail"},
    {"execution_blocked_reason": "empty_position_decision"},
])
def test_failed_heartbeat_uses_shared_attention_body(routing, monkeypatch, flag, locale, failure):
    monkeypatch.setenv(adapter.FLAG, flag)
    monkeypatch.setenv("QSL_NOTIFY_LANG", locale)
    sent, logs = [], []
    publisher = NotificationPublisher(log_message=logs.append, send_message=lambda text: sent.append(text) or True)
    source = report()
    source["strategy_profile"] = "russell_top50_leader_rotation"
    summary = {"execution_status": "no_action", "snapshot_guard_decision": "proceed", **failure}
    original = deepcopy(summary)
    def invoke():
        return adapter.with_run(source, adapter.publish_cycle, publisher,
            notification=RenderedNotification("synthetic private diagnostic", "💓 心跳检测 synthetic private diagnostic"),
            execution=summary, heartbeat=True)
    invoke()
    assert len(sent) == 1
    for body in [*sent, *logs]:
        assert "心跳" not in body and "Heartbeat" not in body
        assert "synthetic private" not in body
        assert "运行时间" in body if locale == "zh" else "Run time" in body
        assert "运行详情" in body if locale == "zh" else "Run details" in body
        assert "下一步" in body if locale == "zh" else "Next:" in body
    assert summary == original
    if flag == "true":
        # The store fixture creates fresh client instances over persisted state.
        # An uncertain boolean receipt cannot authorize a second send on restart.
        invoke()
        assert len(sent) == 1


def test_healthy_empty_account_cycle_only_enters_daily_digest(routing):
    summary = {"execution_status": "no_action", "no_op_reason": "no_signal",
               "positions": [], "equity": 10.0, "orders_submitted": []}
    result, sent = cycle(summary)
    assert result and sent == []
    assert routing[1].writes


@pytest.mark.parametrize("locale", ["zh", "en"])
@pytest.mark.parametrize("fault", [None, {"execution_blocked_reason": "strategy_risk_rejected"},
                                    {"risk_flags": ("no_execute", "unknown_flag")},
                                    {"market_data_retry_required": True},
                                    {"outcome_unknown": True}, {"risk_gate": "REJECT"}])
def test_etf_daily_check_routes_to_digest_unless_independent_fault(routing, monkeypatch, locale, fault):
    from interactive_brokers_platform.notifications.telegram import build_translator
    from us_equity_strategies.account_sizing import append_account_size_warning

    monkeypatch.setenv("QSL_ROUTINE_NOTIFICATION_MODE", "daily_digest")
    execution = {"strategy_profile": "global_etf_rotation", "execution_status": "no_action",
                 "snapshot_guard_decision": "proceed", "actionable": False, "no_op_reason": "proceed",
                 "risk_flags": ("no_execute", "risk_gate:passed"), "risk_gate": "APPROVE",
                 "small_account_warning": True, "portfolio_total_equity": 100,
                 "min_recommended_equity_usd": 200}
    translate = build_translator(locale)
    execution["signal_description"] = append_account_size_warning(translate("daily_check"), execution, translator=translate)
    execution.update(fault or {})
    original = deepcopy(execution)
    assert (adapter._kind(execution) == "routine_cycle") is (fault is None)
    _, sent = cycle(execution)
    assert bool(sent) is (fault is not None)
    payload = next(iter(routing[1].rows.values()))[1]
    assert {event["event_kind"] for row in payload["runs"] for event in row["notification_events"]} == {
        adapter._kind(execution)
    }
    assert execution == original


def test_etf_no_execute_without_positive_daily_check_remains_blocked():
    assert adapter._kind({"strategy_profile": "global_etf_rotation", "execution_status": "no_action",
                          "snapshot_guard_decision": "proceed", "actionable": False,
                          "risk_flags": ("no_execute",), "signal_description": "unknown decision"}) == "blocked_run"


@pytest.mark.parametrize("flag", ["false", "true"])
@pytest.mark.parametrize("locale", ["zh", "en"])
def test_heartbeat_preserves_redacted_diagnostics_and_original_block(routing, monkeypatch, flag, locale):
    monkeypatch.setenv(adapter.FLAG, flag)
    monkeypatch.setenv("QSL_NOTIFY_LANG", locale)
    sent, logs = [], []
    publisher = NotificationPublisher(log_message=logs.append, send_message=lambda text: sent.append(text) or True)
    details = (
        "TypeError: synthetic snapshot failed; pre-existing status; rejected:too_many_positions; "
        "account_id=U00000001 account_alias=synthetic-owner project_id=synthetic-project "
        "synthetic@example.invalid https://synthetic-account.example.invalid/run?token=synthetic-secret "
        "api_key=synthetic-key"
    )
    summary = {"execution_status": "no_action", "snapshot_guard_decision": "proceed",
               "execution_blocked_reason": "rejected:too_many_positions"}
    original = deepcopy(summary)
    def invoke():
        return adapter.with_run(report(), adapter.publish_cycle, publisher,
            notification=RenderedNotification("untrusted legacy body", "💓 Heartbeat untrusted legacy body"),
            execution=summary, heartbeat=True, heartbeat_diagnostics=details)
    invoke()
    assert len(sent) == 1
    for text in [*logs, *sent]:
        assert "TypeError: synthetic snapshot failed" in text
        assert "pre-existing status" in text and "rejected:too_many_positions" in text
        for private in ("U00000001", "synthetic-owner", "synthetic-project", "synthetic@example.invalid",
                        "synthetic-account.example.invalid", "synthetic-secret", "synthetic-key", "untrusted legacy body"):
            assert private not in text
        assert "Next:" in text if locale == "en" else "下一步" in text
    assert summary == original
    if flag == "true":
        invoke()
        assert len(sent) == 1


def _paused_diagnostics():
    return {
        "runtime_control": {
            "configured": True,
            "ok": True,
            "found": True,
            "trading_enabled": False,
            "observation_role": "paused",
            "execution_mode": "paused",
            "reason": "control_plane_paused",
        }
    }


def test_control_plane_paused_dry_run_projects_canonical_paused_row(routing):
    source = report("paused-run", dry_run=True, diagnostics=_paused_diagnostics())
    summary = {"execution_status": "no_op", "no_op_reason": "target_diff_below_threshold", "orders_submitted": []}
    result, sent = cycle(summary, source=source)
    assert result and sent == []
    row = next(iter(routing[1].rows.values()))[1]["runs"][0]
    assert row["actually_ran"] is False
    assert row["cycle_count"] == 0
    assert row["status"] == "ok"
    assert row["execution_status"] == "not_run"
    assert row["reason_code"] == "paused"
    assert row["order_count"] is None and row["fill_count"] is None
    assert row["notification_events"] == []
    assert "execution_mode" not in row


def test_control_plane_paused_archive_bridge_matches_paused_projection(routing):
    import os
    payload = healthy_receipt_report()
    payload.update(run_id="paused-archive-run", dry_run=True, diagnostics=_paused_diagnostics())
    payload["summary"]["notification_digest"]["dry_run"] = True
    payload["summary"]["notification_digest"]["routine"] = False
    payload["summary"]["execution_status"] = "no_op"
    env = {**os.environ, "RUNTIME_TARGET_ENABLED": "true"}
    res = adapter.persist_archived_reports([payload], env, now=NOW + timedelta(minutes=1))
    assert res["uploaded"] is True
    row = next(iter(routing[1].rows.values()))[1]["runs"][0]
    assert row["actually_ran"] is False
    assert row["status"] == "ok"
    assert row["execution_status"] == "not_run"
    assert row["reason_code"] == "paused"
    assert row["notification_events"] == []


@pytest.mark.parametrize(
    ("role", "reason"),
    [
        ("paused", "control_plane_paused"),
        ("snapshot_only", "control_plane_snapshot_only"),
    ],
)
def test_control_plane_paused_noop_archive_backfill_does_not_emit_real_error(routing, role, reason):
    import os
    payload = healthy_receipt_report()
    paused_diag = _paused_diagnostics()
    paused_diag["result"] = reason
    paused_diag["runtime_control"]["observation_role"] = role
    paused_diag["runtime_control"]["execution_mode"] = role
    paused_diag["runtime_control"]["reason"] = reason
    payload.update(run_id=f"paused-noop-{role}", dry_run=True, diagnostics=paused_diag)
    payload["summary"] = {
        **payload["summary"],
        **adapter.build_control_plane_paused_summary(),
        "no_op_reason": reason,
    }
    env = {**os.environ, "RUNTIME_TARGET_ENABLED": "true"}
    assert adapter.persist_paused_run(payload, env=env) is True
    res = adapter.persist_archived_reports([payload], env, now=NOW + timedelta(minutes=1))
    assert res["uploaded"] is True
    row = next(iter(routing[1].rows.values()))[1]["runs"][0]
    assert row["actually_ran"] is False
    assert row["status"] == "ok"
    assert row["execution_status"] == "not_run"
    assert row["reason_code"] == "paused"
    assert row["notification_events"] == []


def test_control_plane_paused_blocked_run_projects_paused_without_alert(routing):
    source = report("paused-blocked-run", dry_run=True, diagnostics=_paused_diagnostics())
    summary = {"execution_status": "blocked", "no_op_reason": "control_plane_paused", "orders_submitted": []}
    result, sent = cycle(summary, source=source)
    assert result and sent == []
    row = next(iter(routing[1].rows.values()))[1]["runs"][0]
    assert row["actually_ran"] is False
    assert row["status"] == "ok"
    assert row["execution_status"] == "not_run"
    assert row["reason_code"] == "paused"
    assert row["notification_events"] == []


def test_control_plane_paused_risk_gate_block_stays_fail_closed(routing):
    source = report("paused-risk-block-run", dry_run=True, diagnostics=_paused_diagnostics())
    summary = {"execution_status": "blocked", "no_op_reason": "rejected:risk_gate", "orders_submitted": []}
    _, sent = cycle(summary, source=source)
    assert sent == ["compact"]
    row = next(iter(routing[1].rows.values()))[1]["runs"][0]
    assert row["status"] == "alert"
    assert row.get("reason_code") != "paused"


def test_control_plane_paused_alert_stays_alert_not_paused(routing):
    source = report("paused-error-run", dry_run=True, diagnostics=_paused_diagnostics())
    summary = {"execution_status": "error", "errors": ["synthetic_failure"]}
    _, sent = cycle(summary, source=source)
    assert sent == ["compact"]
    row = next(iter(routing[1].rows.values()))[1]["runs"][0]
    assert row["status"] == "alert"
    assert row.get("reason_code") != "paused"


@pytest.mark.parametrize(
    "mutation",
    [
        "auth_expired",
        "summary_errors",
        "attention_codes",
        "orders_submitted_count",
        "orders_submitted",
        "orders_pending_count",
        "broker_submission_done",
        "outcome_unknown",
        "submission_halted",
        "reconciliation_required",
        "risk_gate_reason",
        "runtime_risk_limits_reason",
        "unrelated_reason",
        "live_run",
    ],
)
def test_control_plane_paused_archive_bridge_fails_closed_on_faults(routing, mutation):
    import os
    payload = healthy_receipt_report()
    payload.update(run_id=f"paused-fault-{mutation}", dry_run=(mutation != "live_run"), diagnostics=_paused_diagnostics())
    payload["summary"]["notification_digest"]["dry_run"] = payload["dry_run"]
    payload["summary"]["notification_digest"]["routine"] = False
    payload["summary"]["execution_status"] = "blocked"
    reason_map = {
        "risk_gate_reason": "rejected:risk_gate",
        "runtime_risk_limits_reason": "rejected:runtime_risk_limits",
        "unrelated_reason": "unrelated_block_reason",
    }
    payload["summary"]["no_op_reason"] = reason_map.get(mutation, "control_plane_paused")
    if mutation == "auth_expired":
        payload["summary"]["auth_expired"] = True
    elif mutation == "summary_errors":
        payload["summary"]["errors"] = ["synthetic_failure"]
    elif mutation == "attention_codes":
        payload["summary"]["notification_attention_reason_codes"] = ["synthetic_attention"]
    elif mutation == "orders_submitted_count":
        payload["summary"]["orders_submitted_count"] = 1
    elif mutation == "orders_submitted":
        payload["summary"]["orders_submitted"] = [{"status": "submitted"}]
    elif mutation == "orders_pending_count":
        payload["summary"]["orders_pending_count"] = 1
    elif mutation == "broker_submission_done":
        payload["summary"]["broker_submission_done"] = True
    elif mutation == "outcome_unknown":
        payload["summary"]["outcome_unknown"] = True
    elif mutation == "submission_halted":
        payload["summary"]["submission_halted"] = True
    elif mutation == "reconciliation_required":
        payload["summary"]["reconciliation_required"] = True
    env = {**os.environ, "RUNTIME_TARGET_ENABLED": "true"}
    res = adapter.persist_archived_reports([payload], env, now=NOW + timedelta(minutes=1))
    assert res["uploaded"] is True
    row = next(iter(routing[1].rows.values()))[1]["runs"][0]
    assert row["status"] == "alert"
    assert row.get("reason_code") != "paused"


@pytest.mark.parametrize(
    ("is_paused", "summary_extra", "expected_status", "expect_blocked_error"),
    [
        (True, {}, "ok", False),
        (False, {}, "error", True),
        (True, {"no_op_reason": "rejected:risk_gate"}, "error", True),
        (True, {"no_op_reason": "rejected:runtime_risk_limits"}, "error", True),
        (True, {"no_op_reason": "unrelated_block_reason"}, "error", True),
        (True, {"auth_expired": True}, "error", True),
        (True, {"orders_submitted_count": 1}, "error", True),
        (True, {"orders_submitted": [{"status": "submitted"}]}, "error", True),
        (True, {"orders_pending_count": 1}, "error", True),
        (True, {"broker_submission_done": True}, "error", True),
        (True, {"outcome_unknown": True}, "error", True),
        (True, {"submission_halted": True}, "error", True),
        (True, {"reconciliation_required": True}, "error", True),
        (True, {"errors": ["synthetic_error"]}, "error", True),
        (True, {"notification_attention_reason_codes": ["synthetic_attention"]}, "error", True),
    ],
)
def test_handle_request_paused_blocked_suppression_and_fail_closed(
    monkeypatch, is_paused, summary_extra, expected_status, expect_blocked_error
):
    from interactive_brokers_platform import http_routes
    from interactive_brokers_platform.application.runtime_control_client import RuntimeControlDecision

    class _Lock:
        def acquire(self, blocking=False):
            return True
        def release(self):
            return None

    appended_errors = []
    finalized = []
    decision = RuntimeControlDecision(
        configured=True, ok=True, found=True,
        observation_role="paused" if is_paused else "active",
        execution_mode="paused" if is_paused else "live",
        strategy_profile=TARGET["strategy_profile"],
        trading_enabled=not is_paused,
        risk_tier=None, revision=1,
        reason="control_plane_paused" if is_paused else "control_plane_active",
    )
    summary = {
        "execution_status": "blocked",
        "no_op_reason": "control_plane_paused",
        "orders_submitted_count": 0,
        "orders_pending_count": 0,
        **summary_extra,
    }
    cycle_result = SimpleNamespace(
        result="blocked",
        execution_summary=dict(summary),
        reconciliation_record={},
        signal_metadata={},
        target_weights={},
        reconciliation_record_path=None,
    )
    fake_main = SimpleNamespace(
        request=SimpleNamespace(method="POST"),
        RUNTIME_SETTINGS=SimpleNamespace(runtime_target_enabled=True),
        ACCOUNT_GROUP="synthetic-acct",
        SERVICE_NAME="synthetic-service",
        STRATEGY_PROFILE=TARGET["strategy_profile"],
        MARKET="US",
        MARKET_CALENDAR="NYSE",
        MARKET_TIMEZONE="America/New_York",
        STRATEGY_RUN_LOCK=_Lock(),
        os=SimpleNamespace(getenv=lambda k, d=None: "true" if k == "IBKR_FORCE_RUN" else d),
        build_request_log_context=lambda: object(),
        build_execution_report=lambda _ctx, dry_run_only_override=None: {
            "run_id": "route-paused-test",
            "dry_run": bool(dry_run_only_override),
            "errors": [],
            "diagnostics": {},
            "summary": {},
        },
        signal_provenance=SimpleNamespace(reset=lambda: None, snapshot=lambda: None),
        load_strategy_plugin_signals=lambda: ((), None),
        attach_strategy_plugin_report=lambda *_a, **_kw: None,
        log_runtime_event=lambda *_a, **_kw: None,
        is_market_open_now=lambda **_kw: True,
        dca_execution_unsupported_reason=lambda *_a, **_kw: None,
        IBKR_FRACTIONAL_EQUITY_API_UNSUPPORTED_SKIP_REASON="fractional",
        publish_strategy_plugin_alerts=lambda *_a, **_kw: None,
        with_notification_run=lambda _rep, fn, **_kw: fn(),
        run_strategy_core=lambda **_kw: cycle_result,
        coerce_strategy_cycle_result=lambda res: res,
        build_signal_snapshot=lambda **_kw: {},
        _has_signal_snapshot_details=lambda *_a, **_kw: False,
        _build_cycle_report_summary=lambda *_a, **_kw: dict(summary),
        _build_notification_delivery_log_for_report=lambda **_kw: None,
        _build_notification_delivery_summary=lambda *_a, **_kw: None,
        _is_execution_failure=lambda status, _reason: status == "blocked",
        append_runtime_report_error=lambda rep, **kw: appended_errors.append(kw) or rep["errors"].append(kw),
        attach_cycle_execution_receipt=lambda *_a, **_kw: None,
        finalize_runtime_report=lambda rep, **kw: finalized.append(kw["status"]) or rep.update(kw),
        attach_signal_data_provenance=lambda *_a, **_kw: None,
        persist_execution_report=lambda *_a, **_kw: "synthetic-report-path",
        attach_terminal_fallback_execution_receipt=lambda *_a, **_kw: None,
        RuntimeDeadlineExceeded=RuntimeError,
        IBKRGatewayUnavailableError=RuntimeError,
        IBKRTradingPermissionError=RuntimeError,
        IBKRPortfolioSnapshotUnavailableError=RuntimeError,
    )
    monkeypatch.setattr(http_routes, "main", fake_main)
    monkeypatch.setattr(
        http_routes,
        "_apply_runtime_control_gate",
        lambda *_a, **_kw: (True if is_paused else None, decision),
    )
    _body, code = http_routes._handle_request(dry_run_only_override=False, persist_report=False)
    assert code == 200
    assert finalized == [expected_status]
    assert bool(appended_errors) is expect_blocked_error


def _run_control_plane_early_exit(monkeypatch, *, role, reason, run_id):
    from interactive_brokers_platform import http_routes
    from interactive_brokers_platform.application.runtime_control_client import RuntimeControlDecision
    from quant_platform_kit.common.execution_receipts import build_execution_receipt

    decision = RuntimeControlDecision(
        configured=True, ok=True, found=True,
        observation_role=role, execution_mode=role,
        strategy_profile=TARGET["strategy_profile"], trading_enabled=False,
        risk_tier=None, revision=1, reason=reason,
    )
    persisted_reports = []
    sent_alerts = []
    unexpected_calls = []

    def unexpected(name):
        def call(*_args, **_kwargs):
            unexpected_calls.append(name)
            pytest.fail(f"{name} must not run during a control-plane early exit")
        return call

    fake_main = SimpleNamespace(
        request=SimpleNamespace(method="POST"),
        RUNTIME_SETTINGS=SimpleNamespace(runtime_target_enabled=True),
        ACCOUNT_GROUP="synthetic-acct",
        SERVICE_NAME=TARGET["service_name"],
        STRATEGY_PROFILE=TARGET["strategy_profile"],
        NOTIFY_LANG="zh",
        build_request_log_context=lambda: object(),
        build_execution_report=lambda _ctx, dry_run_only_override=None: {
            "schema_version": "runtime_report.v1",
            "platform": "ibkr",
            "strategy_profile": TARGET["strategy_profile"],
            "service_name": TARGET["service_name"],
            "runtime_target": deepcopy(TARGET),
            "run_id": run_id,
            "started_at": NOW.isoformat(),
            "finished_at": (NOW + timedelta(seconds=1)).isoformat(),
            "dry_run": bool(dry_run_only_override),
            "errors": [],
            "diagnostics": {},
            "summary": {},
        },
        signal_provenance=SimpleNamespace(reset=lambda: None, snapshot=lambda: None),
        attach_cycle_execution_receipt=lambda rep, _summary, _rec, execution_failed=False: rep.update(
            execution_receipt=build_execution_receipt(
                platform="ibkr",
                strategy_profile=TARGET["strategy_profile"],
                strategy_revision="a" * 40,
                execution_mode="paper",
                outcome="no_action",
                observed_at=NOW,
            )
        ),
        finalize_runtime_report=lambda rep, **kw: rep.update(
            status=kw["status"],
            summary=kw["summary"],
            diagnostics={**(rep.get("diagnostics") or {}), **(kw.get("diagnostics") or {})},
        ),
        log_runtime_event=lambda *_a, **_kw: None,
        attach_signal_data_provenance=lambda *_a, **_kw: None,
        attach_terminal_fallback_execution_receipt=lambda *_a, **_kw: None,
        persist_execution_report=lambda rep, **_kw: persisted_reports.append(deepcopy(rep)) or "gs://example-bucket/report.json",
        send_tg_message=lambda msg: sent_alerts.append(msg) or True,
        load_strategy_plugin_signals=unexpected("load_strategy_plugin_signals"),
        run_strategy_core=unexpected("run_strategy_core"),
        RuntimeDeadlineExceeded=RuntimeError,
        IBKRGatewayUnavailableError=RuntimeError,
        IBKRTradingPermissionError=RuntimeError,
        IBKRPortfolioSnapshotUnavailableError=RuntimeError,
    )
    monkeypatch.setattr(http_routes, "main", fake_main)
    monkeypatch.setattr(
        http_routes,
        "_apply_runtime_control_gate",
        lambda *_a, **_kw: (True, decision),
    )
    result = http_routes._handle_request(persist_report=True)
    assert unexpected_calls == []
    return result, persisted_reports, sent_alerts


def test_handle_request_control_plane_paused_early_exits_and_passes_heartbeat(routing, monkeypatch):
    from scripts import execution_report_heartbeat as heartbeat

    (body, code), persisted_reports, sent_alerts = _run_control_plane_early_exit(
        monkeypatch, role="paused", reason="control_plane_paused", run_id="paused-early-exit-run",
    )
    assert (body, code) == ("Control Plane Paused", 200)
    assert sent_alerts == []
    assert len(persisted_reports) == 1
    rep = persisted_reports[0]
    assert rep["status"] == "ok"
    assert rep["dry_run"] is True
    assert rep["summary"]["execution_status"] == "no_op"
    assert rep["summary"]["no_op_reason"] == "control_plane_paused"
    # Candidate persisted canonically as paused
    row = next(iter(routing[1].rows.values()))[1]["runs"][0]
    assert row["actually_ran"] is False
    assert row["status"] == "ok"
    assert row["execution_status"] == "not_run"
    assert row["reason_code"] == "paused"
    assert row["notification_events"] == []
    # Heartbeat accepts and quiets the paused report without alerts
    assert heartbeat._is_accepted_report(rep)[0] is True
    assert heartbeat._is_quiet_report(rep, now=NOW + timedelta(minutes=1)) is True


def test_handle_request_snapshot_only_early_exits_like_control_plane_paused(routing, monkeypatch):
    from scripts import execution_report_heartbeat as heartbeat

    (body, code), persisted_reports, sent_alerts = _run_control_plane_early_exit(
        monkeypatch,
        role="snapshot_only",
        reason="control_plane_snapshot_only",
        run_id="snapshot-only-early-exit-run",
    )
    assert (body, code) == ("Control Plane Paused", 200)
    assert sent_alerts == []
    assert len(persisted_reports) == 1
    rep = persisted_reports[0]
    assert rep["status"] == "ok"
    assert rep["dry_run"] is True
    assert rep["summary"] == {
        "execution_status": "no_op",
        "no_op_reason": "control_plane_paused",
        "orders_submitted_count": 0,
        "orders_pending_count": 0,
        "orders_filled_count": 0,
        "orders_partially_filled_count": 0,
        "notification_digest": {
            "schema_version": "qsl.notification_cycle.v1",
            "dry_run": True,
            "routine": False,
            "order_count": None,
            "fill_count": None,
        },
    }
    # The snapshot-only decision follows the same canonical paused candidate path.
    row = next(iter(routing[1].rows.values()))[1]["runs"][0]
    assert row["actually_ran"] is False
    assert row["status"] == "ok"
    assert row["execution_status"] == "not_run"
    assert row["reason_code"] == "paused"
    assert row["notification_events"] == []
    assert heartbeat._is_accepted_report(rep)[0] is True
    assert heartbeat._is_quiet_report(rep, now=NOW + timedelta(minutes=1)) is True


def test_handle_request_paused_early_exit_alerts_when_candidate_unconfirmed(routing, monkeypatch):
    from interactive_brokers_platform import http_routes
    from interactive_brokers_platform.application.runtime_control_client import RuntimeControlDecision
    from quant_platform_kit.common.execution_receipts import build_execution_receipt

    routing[1].ack = False
    paused_decision = RuntimeControlDecision(
        configured=True, ok=True, found=True,
        observation_role="paused", execution_mode="paused",
        strategy_profile=TARGET["strategy_profile"], trading_enabled=False,
        risk_tier=None, revision=1, reason="control_plane_paused",
    )
    sent_alerts = []
    fake_main = SimpleNamespace(
        request=SimpleNamespace(method="POST"),
        RUNTIME_SETTINGS=SimpleNamespace(runtime_target_enabled=True),
        NOTIFY_LANG="zh",
        build_request_log_context=lambda: object(),
        build_execution_report=lambda _ctx, dry_run_only_override=None: {
            "schema_version": "runtime_report.v1",
            "platform": "ibkr",
            "strategy_profile": TARGET["strategy_profile"],
            "service_name": TARGET["service_name"],
            "runtime_target": deepcopy(TARGET),
            "run_id": "paused-unconfirmed-run",
            "started_at": NOW.isoformat(),
            "finished_at": (NOW + timedelta(seconds=1)).isoformat(),
            "dry_run": bool(dry_run_only_override),
            "errors": [],
            "diagnostics": {},
            "summary": {},
        },
        signal_provenance=SimpleNamespace(reset=lambda: None, snapshot=lambda: None),
        attach_cycle_execution_receipt=lambda rep, _summary, _rec, execution_failed=False: rep.update(
            execution_receipt=build_execution_receipt(
                platform="ibkr",
                strategy_profile=TARGET["strategy_profile"],
                strategy_revision="a" * 40,
                execution_mode="paper",
                outcome="no_action",
                observed_at=NOW,
            )
        ),
        finalize_runtime_report=lambda rep, **kw: rep.update(
            status=kw["status"],
            summary=kw["summary"],
            diagnostics={**(rep.get("diagnostics") or {}), **(kw.get("diagnostics") or {})},
        ),
        log_runtime_event=lambda *_a, **_kw: None,
        attach_signal_data_provenance=lambda *_a, **_kw: None,
        attach_terminal_fallback_execution_receipt=lambda *_a, **_kw: None,
        send_tg_message=lambda msg: sent_alerts.append(msg) or True,
        run_strategy_core=lambda **_kw: pytest.fail("paused early exit must not run strategy"),
        RuntimeDeadlineExceeded=RuntimeError,
        IBKRGatewayUnavailableError=RuntimeError,
        IBKRTradingPermissionError=RuntimeError,
        IBKRPortfolioSnapshotUnavailableError=RuntimeError,
    )
    monkeypatch.setattr(http_routes, "main", fake_main)
    monkeypatch.setattr(http_routes, "_apply_runtime_control_gate", lambda *_a, **_kw: (True, paused_decision))
    body, code = http_routes._handle_request(persist_report=False)
    assert (body, code) == ("Control Plane Paused", 200)
    assert len(routing[1].writes) == 1  # Confirms alert came from ack=False write failure, not skipped qualification
    assert len(sent_alerts) == 1
    assert "汇总候选写入未确认" in sent_alerts[0]


@pytest.mark.parametrize(
    ("override", "decision_kwargs"),
    [
        # Explicit /dry-run drill must still run strategy even with a confirmed paused decision
        (True, {"ok": True, "found": True, "trading_enabled": False, "observation_role": "paused", "reason": "control_plane_paused"}),
        (None, {"ok": False, "found": False, "trading_enabled": False, "observation_role": "paused", "reason": "control_plane_unreachable"}),
        (None, {"ok": True, "found": False, "trading_enabled": False, "observation_role": "paused", "reason": "account_not_found_in_control_plane"}),
        (None, {"ok": True, "found": True, "trading_enabled": True, "observation_role": "paused", "reason": "control_plane_paused"}),
        (None, {"ok": True, "found": True, "trading_enabled": False, "observation_role": "active", "reason": "control_plane_paused"}),
        (None, {"ok": True, "found": True, "trading_enabled": False, "observation_role": "paused", "reason": "paused"}),
    ],
)
def test_handle_request_does_not_early_exit_on_drill_or_control_errors(monkeypatch, override, decision_kwargs):
    from interactive_brokers_platform import http_routes
    from interactive_brokers_platform.application.runtime_control_client import RuntimeControlDecision

    class _Lock:
        def acquire(self, blocking=False):
            return True
        def release(self):
            return None

    decision = RuntimeControlDecision(
        configured=True,
        execution_mode="paused",
        strategy_profile=TARGET["strategy_profile"],
        risk_tier=None,
        revision=1,
        **decision_kwargs,
    )
    strategy_called = []
    cycle_result = SimpleNamespace(
        result="ok",
        execution_summary={"execution_status": "no_op", "orders_submitted_count": 0},
        reconciliation_record={},
        signal_metadata={},
        target_weights={},
        reconciliation_record_path=None,
    )
    fake_main = SimpleNamespace(
        request=SimpleNamespace(method="POST"),
        RUNTIME_SETTINGS=SimpleNamespace(runtime_target_enabled=True),
        ACCOUNT_GROUP="synthetic-acct",
        SERVICE_NAME=TARGET["service_name"],
        STRATEGY_PROFILE=TARGET["strategy_profile"],
        MARKET="US",
        MARKET_CALENDAR="NYSE",
        MARKET_TIMEZONE="America/New_York",
        STRATEGY_RUN_LOCK=_Lock(),
        os=SimpleNamespace(getenv=lambda k, d=None: "true" if k == "IBKR_FORCE_RUN" else d),
        build_request_log_context=lambda: object(),
        build_execution_report=lambda _ctx, dry_run_only_override=None: {
            "run_id": "non-short-circuit",
            "dry_run": bool(dry_run_only_override),
            "errors": [],
            "diagnostics": {},
            "summary": {},
        },
        signal_provenance=SimpleNamespace(reset=lambda: None, snapshot=lambda: None),
        load_strategy_plugin_signals=lambda: ((), None),
        attach_strategy_plugin_report=lambda *_a, **_kw: None,
        log_runtime_event=lambda *_a, **_kw: None,
        is_market_open_now=lambda **_kw: True,
        dca_execution_unsupported_reason=lambda *_a, **_kw: None,
        IBKR_FRACTIONAL_EQUITY_API_UNSUPPORTED_SKIP_REASON="fractional",
        publish_strategy_plugin_alerts=lambda *_a, **_kw: None,
        with_notification_run=lambda _rep, fn, **_kw: fn(),
        run_strategy_core=lambda **_kw: strategy_called.append(True) or cycle_result,
        coerce_strategy_cycle_result=lambda res: res,
        build_signal_snapshot=lambda **_kw: {},
        _has_signal_snapshot_details=lambda *_a, **_kw: False,
        _build_cycle_report_summary=lambda *_a, **_kw: {"execution_status": "no_op", "orders_submitted_count": 0},
        _build_notification_delivery_log_for_report=lambda **_kw: None,
        _build_notification_delivery_summary=lambda *_a, **_kw: None,
        _is_execution_failure=lambda *_a, **_kw: False,
        append_runtime_report_error=lambda *_a, **_kw: None,
        attach_cycle_execution_receipt=lambda *_a, **_kw: None,
        finalize_runtime_report=lambda rep, **kw: rep.update(kw),
        attach_signal_data_provenance=lambda *_a, **_kw: None,
        attach_terminal_fallback_execution_receipt=lambda *_a, **_kw: None,
        RuntimeDeadlineExceeded=RuntimeError,
        IBKRGatewayUnavailableError=RuntimeError,
        IBKRTradingPermissionError=RuntimeError,
        IBKRPortfolioSnapshotUnavailableError=RuntimeError,
    )
    monkeypatch.setattr(http_routes, "main", fake_main)
    monkeypatch.setattr(http_routes, "_apply_runtime_control_gate", lambda *_a, **_kw: (True, decision))
    _body, code = http_routes._handle_request(dry_run_only_override=override, persist_report=False)
    assert code == 200
    assert strategy_called == [True]
