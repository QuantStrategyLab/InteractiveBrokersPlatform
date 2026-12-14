"""Unit tests for revision-independent stable IBKR account-facts source binding IDs."""

from __future__ import annotations

import copy

from scripts import publish_account_facts_from_report as publisher


def _sample_report(revision: str = "ibkr-svc-00001-aaa") -> dict:
    return {
        "schema_version": publisher.RUNTIME_REPORT_SCHEMA,
        "platform": "interactive_brokers",
        "deploy_target": "cloud_run",
        "project_id": "example-gcp-project",
        "service_name": "ibkr-example-service",
        "account_scope": "live",
        "started_at": "2026-10-13T11:55:00Z",
        "finished_at": "2026-10-13T11:59:58Z",
        "runtime_target": {
            "account_selector": ["U00001234"],
            "deployment_selector": "live",
        },
        "diagnostics": {
            "runtime_revision": revision,
        },
        "runtime_release_receipt": {
            "runtime_revision": revision,
        },
        "summary": {
            "account_facts": {
                "schema_version": publisher.SNAPSHOT_SCHEMA,
                "account_ids": ["U00001234"],
                "currency": "USD",
                "observed_at": "2026-10-13T11:58:00Z",
                "net_assets": "100.00",
                "cash": [{"currency": "USD", "cash_balance": "100.00", "source_tag": "TotalCashBalance"}],
            }
        },
    }


def _expected(revision: str = "ibkr-svc-00001-aaa") -> dict:
    return {
        "target_id": "ibkr-example-live",
        "expected_report_prefix": "gs://example-bucket/reports/ibkr",
        "source_report_uri": "gs://example-bucket/reports/ibkr/2026-10/20261013T115958Z.json",
        "expected_project_id": "example-gcp-project",
        "expected_service_name": "ibkr-example-service",
        "expected_runtime_revision": revision,
        "expected_account_scope": "live",
        "expected_account_selector": ["U00001234"],
        "expected_deployment_selector": "live",
    }


def test_stable_binding_is_invariant_across_cloud_run_revisions():
    r1 = publisher.project_ibkr_account_facts_history(
        _sample_report("ibkr-svc-00001-aaa"),
        **_expected("ibkr-svc-00001-aaa"),
        stable_binding=True,
    )
    r2 = publisher.project_ibkr_account_facts_history(
        _sample_report("ibkr-svc-00002-bbb"),
        **_expected("ibkr-svc-00002-bbb"),
        stable_binding=True,
    )
    assert r1["source_binding"]["id"] == r2["source_binding"]["id"]
    assert r1["source_binding"]["id"] == publisher._stable_bound_source_id(
        project_id="example-gcp-project",
        service_name="ibkr-example-service",
        account_scope="live",
        account_selector=("U00001234",),
        deployment_selector="live",
    )


def test_default_legacy_binding_remains_revision_coupled_for_backward_compat():
    r1 = publisher.project_ibkr_account_facts_history(
        _sample_report("ibkr-svc-00001-aaa"),
        **_expected("ibkr-svc-00001-aaa"),
    )
    r2 = publisher.project_ibkr_account_facts_history(
        _sample_report("ibkr-svc-00002-bbb"),
        **_expected("ibkr-svc-00002-bbb"),
    )
    assert r1["source_binding"]["id"] != r2["source_binding"]["id"]


def test_stable_binding_preserves_fail_closed_revision_and_receipt_checks():
    mismatch = publisher.project_ibkr_account_facts_history(
        _sample_report("ibkr-svc-00001-aaa"),
        **_expected("ibkr-svc-00002-bbb"),
        stable_binding=True,
    )
    assert mismatch["status"] == "skipped"
    assert mismatch["reason"] == "runtime_target_mismatch"

    bad_receipt = copy.deepcopy(_sample_report("ibkr-svc-00001-aaa"))
    bad_receipt["runtime_release_receipt"]["runtime_revision"] = "ibkr-svc-00099-zzz"
    receipt_mismatch = publisher.project_ibkr_account_facts_history(
        bad_receipt,
        **_expected("ibkr-svc-00001-aaa"),
        stable_binding=True,
    )
    assert receipt_mismatch["status"] == "skipped"
    assert receipt_mismatch["reason"] == "runtime_target_mismatch"


def test_stable_binding_changes_when_any_logical_identity_field_changes():
    base = publisher._stable_bound_source_id(
        project_id="example-gcp-project",
        service_name="ibkr-example-service",
        account_scope="live",
        account_selector=("U00001234",),
        deployment_selector="live",
    )
    for field, value in (
        ("project_id", "other-project"),
        ("service_name", "other-service"),
        ("account_scope", "paper"),
        ("account_selector", ("U00009999",)),
        ("deployment_selector", "shadow"),
    ):
        kwargs = dict(
            project_id="example-gcp-project",
            service_name="ibkr-example-service",
            account_scope="live",
            account_selector=("U00001234",),
            deployment_selector="live",
        )
        kwargs[field] = value
        assert publisher._stable_bound_source_id(**kwargs) != base


def test_flex_period_return_honors_stable_binding_flag():
    from scripts import publish_ibkr_flex_period_return as flex

    env_base = {
        "IBKR_ACCOUNT_FACTS_PROJECT_ID": "example-gcp-project",
        "IBKR_ACCOUNT_FACTS_SERVICE_NAME": "ibkr-example-service",
        "IBKR_ACCOUNT_FACTS_RUNTIME_REVISION": "ibkr-svc-00001-aaa",
        "IBKR_ACCOUNT_FACTS_ACCOUNT_SCOPE": "live",
        "IBKR_ACCOUNT_FACTS_DEPLOYMENT_SELECTOR": "live",
        "IBKR_ACCOUNT_FACTS_ACCOUNT_SELECTOR_JSON": '["U00001234"]',
    }
    cfg = {"account_scope": "live", "expected_account_ids": ["U00001234"]}
    legacy_1 = flex._primary_source_binding_id(env_base, cfg)
    legacy_2 = flex._primary_source_binding_id(
        {**env_base, "IBKR_ACCOUNT_FACTS_RUNTIME_REVISION": "ibkr-svc-00002-bbb"}, cfg,
    )
    assert legacy_1 != legacy_2

    stable_1 = flex._primary_source_binding_id({**env_base, "IBKR_ACCOUNT_FACTS_STABLE_BINDING": "true"}, cfg)
    stable_2 = flex._primary_source_binding_id(
        {**env_base, "IBKR_ACCOUNT_FACTS_RUNTIME_REVISION": "ibkr-svc-00002-bbb", "IBKR_ACCOUNT_FACTS_STABLE_BINDING": "true"},
        cfg,
    )
    assert stable_1 == stable_2
    assert stable_1 == publisher._stable_bound_source_id(
        project_id="example-gcp-project",
        service_name="ibkr-example-service",
        account_scope="live",
        account_selector=("U00001234",),
        deployment_selector="live",
    )


def test_runtime_daily_header_uses_stable_id_only_when_enabled(monkeypatch):
    from scripts import publish_ibkr_runtime_daily as daily_publisher

    expected = {
        "expected_project_id": "example-gcp-project",
        "expected_service_name": "ibkr-example-service",
        "expected_account_scope": "live",
        "expected_account_selector": ("U00001234",),
        "expected_deployment_selector": "live",
    }
    identity = {name: expected["expected_" + name] for name in (
        "project_id", "service_name", "account_scope", "account_selector", "deployment_selector")}
    stable_id = publisher._stable_bound_source_id(**identity)
    legacy_id = publisher._bound_source_id(**identity, runtime_revision="ibkr-svc-00001-aaa")
    seen = []

    class Boom(Exception):
        pass

    def stop_after_header(**_kwargs):
        raise Boom

    monkeypatch.setattr(daily_publisher.daily, "project_ibkr_runtime_daily", lambda *a, **k: None)
    monkeypatch.setattr(daily_publisher.daily, "project_ibkr_runtime_daily_from_archive", stop_after_header)
    real = publisher._stable_bound_source_id
    monkeypatch.setattr(publisher, "_stable_bound_source_id", lambda **k: seen.append(real(**k)) or seen[-1])

    kwargs = dict(target_key="t", account_key="a", business_date="2026-09-29", observed_at=None,
                  token="fixture-token", origin="https://fixture.example")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_STABLE_BINDING", "true")
    try:
        daily_publisher.publish_once(expected=dict(expected), **kwargs)
    except Boom:
        pass
    assert seen == [stable_id] and stable_id != legacy_id

    # With the flag off the legacy revision-bound id must still be used.
    seen.clear()
    legacy_seen = []
    real_legacy = publisher._bound_source_id
    monkeypatch.setattr(publisher, "_bound_source_id", lambda **k: legacy_seen.append(real_legacy(**k)) or legacy_seen[-1])
    monkeypatch.delenv("IBKR_ACCOUNT_FACTS_STABLE_BINDING")
    try:
        daily_publisher.publish_once(
            expected={**expected, "expected_runtime_revision": "ibkr-svc-00001-aaa"}, **kwargs)
    except Boom:
        pass
    assert seen == [] and legacy_seen == [legacy_id]


def test_account_facts_workflows_enable_stable_binding():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / ".github" / "workflows"
    for name in (
        "execution-report-heartbeat.yml",
        "publish-ibkr-primary-day-once.yml",
        "publish-ibkr-flex-period-return.yml",
        "check-ibkr-flex-configuration.yml",
    ):
        assert 'IBKR_ACCOUNT_FACTS_STABLE_BINDING: "true"' in (root / name).read_text(encoding="utf-8"), name
