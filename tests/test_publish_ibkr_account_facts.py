from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

import scripts.publish_account_facts_from_report as publisher
from scripts.publish_account_facts_from_report import (
    project_ibkr_account_facts_history,
)


def _report() -> dict[str, object]:
    observed_at = datetime(2026, 9, 30, 1, 0, 1, tzinfo=timezone.utc)
    started_at = observed_at.replace(microsecond=0)
    finished_at = observed_at.replace(microsecond=0).replace(second=2)
    return {
        "schema_version": "runtime_report.v1",
        "platform": "interactive_brokers",
        "deploy_target": "cloud_run",
        "project_id": "example-project",
        "service_name": "ibkr-primary-service",
        "account_scope": "live-primary",
        "runtime_target": {
            "account_selector": ["U00000001"],
            "deployment_selector": "live-primary",
        },
        "diagnostics": {"runtime_revision": "runtime-revision-001"},
        "runtime_release_receipt": {"attestation_state": "legacy_unattested"},
        "started_at": started_at.isoformat().replace("+00:00", "Z"),
        "finished_at": finished_at.isoformat().replace("+00:00", "Z"),
        "summary": {
            "account_facts": {
                "schema_version": "ibkr_account_snapshot.v1",
                "account_ids": ["U00000001"],
                "currency": "USD",
                "observed_at": observed_at.isoformat().replace("+00:00", "Z"),
                "net_assets": "12345.6700",
                "cash": [
                    {"currency": "USD", "cash_balance": "100.00", "source_tag": "$LEDGER-CashBalance"},
                    {"currency": "HKD", "cash_balance": "-0.01", "source_tag": "CashBalance"},
                ],
            }
        },
    }


def _project(report: dict[str, object]) -> dict[str, object]:
    return project_ibkr_account_facts_history(
        report,
        target_id="ibkr-primary",
        expected_report_prefix="gs://qsl-runtime-reports/ibkr",
        source_report_uri="gs://qsl-runtime-reports/ibkr/report-1.json",
        expected_project_id="example-project",
        expected_service_name="ibkr-primary-service",
        expected_runtime_revision="runtime-revision-001",
        expected_account_scope="live-primary",
        expected_account_selector=["U00000001"],
        expected_deployment_selector="live-primary",
    )


def _stable_report() -> dict[str, object]:
    report = _report()
    report["service_name"] = "ibkr-svc"
    report["diagnostics"] = {"runtime_revision": "ibkr-svc-00001-abc"}
    return report


def _stable_project(report: dict[str, object], **overrides) -> dict[str, object]:
    expected = {
        "target_id": "ibkr-primary",
        "expected_report_prefix": "gs://example-reports/ibkr",
        "source_report_uri": "gs://example-reports/ibkr/report-1.json",
        "expected_project_id": "example-project",
        "expected_service_name": "ibkr-svc",
        "expected_runtime_revision": "",
        "expected_account_scope": "live-primary",
        "expected_account_selector": ["U00000001"],
        "expected_deployment_selector": "live-primary",
        "stable_binding": True,
        "allow_unpinned_revision": True,
    }
    expected.update(overrides)
    return project_ibkr_account_facts_history(report, **expected)


def _observability_publish_args():
    return {
        "source_report_uri": "gs://qsl-runtime-reports/ibkr/report-1.json",
        "sync_url": publisher.IBKR_ACCOUNT_FACTS_SYNC_URL, "sync_token": "TOKEN_CANARY",
        "target_id": "ibkr-primary", "expected_report_prefix": "gs://qsl-runtime-reports/ibkr",
        "expected_project_id": "example-project", "expected_service_name": "ibkr-primary-service",
        "expected_runtime_revision": "runtime-revision-001", "expected_account_scope": "live-primary",
        "expected_account_selector": ["U00000001"], "expected_deployment_selector": "live-primary",
    }


@pytest.mark.parametrize("age,direction", [
    (129600, None), (129600.000001, "too_old"), (-300, None), (-300.000001, "future"),
])
def test_stale_observability_strict_boundaries_and_pre_post_rejection(monkeypatch, capsys, age, direction):
    requests = []

    class Response:
        status = 201

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, _limit):
            return b'{"ok":true,"stored":true,"unchanged":false}'

    class Opener:
        def open(self, request, *, timeout):
            requests.append(request)
            return Response()

    monkeypatch.setattr(publisher, "build_opener", lambda *_args: Opener())
    observed = datetime(2026, 9, 30, 1, 0, 1, tzinfo=timezone.utc)
    result = publisher.publish_ibkr_account_facts_history(
        _report(), now=observed + timedelta(seconds=age), **_observability_publish_args(),
    )
    publisher._print_cli_result(result)
    lines = capsys.readouterr().out.splitlines()
    if direction is None:
        assert result == {"status": "published"}
        assert lines == ["published:unknown"]
        assert len(requests) == 1
    else:
        assert result == {"status": "skipped", "reason": "observation_stale", "age_seconds": age, "direction": direction}
        assert lines[0] == "skipped:observation_stale"
        assert json.loads(lines[1]) == {"reason": "observation_stale", "age_seconds": age, "direction": direction}
        assert requests == []
        # Staleness must still win before endpoint/auth validation and any POST.
        result = publisher.publish_ibkr_account_facts_history(
            _report(), now=observed + timedelta(seconds=age),
            **{**_observability_publish_args(), "sync_url": "https://URI_CANARY.invalid", "sync_token": ""},
        )
        assert result["reason"] == "observation_stale"
        assert requests == []


@pytest.mark.parametrize("age,direction", [(129601, "too_old"), (-301, "future")])
def test_stale_observability_cli_preserves_exit_and_hides_private_input(monkeypatch, capsys, age, direction):
    observed = datetime(2026, 9, 30, 1, 0, 1, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return observed + timedelta(seconds=age)

    env = {
        "IBKR_ACCOUNT_FACTS_TARGET": "primary-live",
        "IBKR_ACCOUNT_FACTS_REPORT_PREFIX": "gs://URI_CANARY/reports",
        "IBKR_ACCOUNT_FACTS_TARGET_ID": "private-target-canary",
        "IBKR_ACCOUNT_FACTS_PROJECT_ID": "PROJECT_CANARY",
        "IBKR_ACCOUNT_FACTS_SERVICE_NAME": "SERVICE_CANARY",
        "IBKR_ACCOUNT_FACTS_RUNTIME_REVISION": "REVISION_CANARY",
        "IBKR_ACCOUNT_FACTS_ACCOUNT_SCOPE": "SCOPE_CANARY",
        "IBKR_ACCOUNT_FACTS_ACCOUNT_SELECTOR_JSON": '["U987654321"]',
        "IBKR_ACCOUNT_FACTS_DEPLOYMENT_SELECTOR": "DEPLOYMENT_CANARY",
        "IBKR_ACCOUNT_FACTS_SYNC_URL": publisher.IBKR_ACCOUNT_FACTS_SYNC_URL,
        "IBKR_ACCOUNT_FACTS_SYNC_TOKEN": "TOKEN_CANARY",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("IBKR_ACCOUNT_FACTS_REPORT_NAME", raising=False)
    monkeypatch.setattr(publisher, "datetime", FrozenDateTime)
    monkeypatch.setattr(publisher, "_latest_report_uri", lambda **_kwargs: "gs://URI_CANARY/reports/PRIVATE_FILENAME.json")
    report = _report()
    report["summary"]["account_facts"]["net_assets"] = "987654321.12"
    report["summary"]["account_facts"]["account_ids"] = ["U987654321"]
    monkeypatch.setattr(publisher, "_load_gcs_report", lambda *_args, **_kwargs: report)
    monkeypatch.setattr(publisher, "build_opener", lambda *_args: pytest.fail("stale must stop before POST"))
    assert publisher.main() == 1
    output = capsys.readouterr().out
    lines = output.splitlines()
    assert lines[0] == "skipped:observation_stale"
    assert len(lines) == 2
    assert json.loads(lines[1]) == {"reason": "observation_stale", "age_seconds": age, "direction": direction}
    for forbidden in ["CANARY", "PRIVATE", "U987654321", "987654321.12", "gs://", "2026-", "observed_at", "now", "fingerprint", "selection_mode"]:
        assert forbidden not in output


@pytest.mark.parametrize("age,direction", [
    (float("nan"), "too_old"), (float("inf"), "too_old"), (-float("inf"), "future"),
    (True, "too_old"), ("ACCOUNT_CANARY", "too_old"), ({"asset": "ASSET_CANARY"}, "future"),
    (129601.0, "too_old\nURI_CANARY"), (-301.0, "too_old"), (129601.0, "future"),
    (129600.0, "too_old"), (-300.0, "future"), (None, "future"),
])
def test_stale_observability_does_not_format_forged_metadata(age, direction, capsys):
    publisher._print_cli_result({
        "status": "skipped", "reason": "observation_stale", "age_seconds": age, "direction": direction,
        "source_report_uri": "gs://URI_CANARY", "observed_at": "TIME_CANARY", "account": "ACCOUNT_CANARY",
    })
    assert capsys.readouterr().out == "skipped:observation_stale\n"


@pytest.mark.parametrize("status,reason", [("published", "unknown"), ("unchanged", "observation_unchanged"), ("skipped", "account_facts_invalid"), ("skipped", "publish_target_invalid")])
def test_stale_observability_leaves_other_cli_results_unchanged(status, reason, capsys):
    publisher._print_cli_result({"status": status, "reason": reason, "age_seconds": 129601.0, "direction": "too_old"})
    assert capsys.readouterr().out == f"{status}:{reason}\n"


def _additional_targets() -> dict[str, dict[str, object]]:
    return {
        f"additional-{index}": {
            "project_id": f"private-project-{index}",
            "report_prefix": f"gs://private-bucket/reports/target-{index}",
            "target_id": f"private-target-{index}",
            "service_name": f"private-service-{index}",
            "runtime_revision": f"private-revision-{index}",
            "account_scope": f"private-scope-{index}",
            "account_selector": [f"U0000001{index}"],
            "deployment_selector": f"private-deployment-{index}",
        }
        for index in range(1, 4)
    }


@pytest.mark.parametrize(
    "mutation",
    [
        "missing_slot",
        "extra_slot",
        "duplicate_identity",
        "duplicate_target",
        "duplicate_prefix",
        "duplicate_prefix_with_slash",
        "missing_field",
        "extra_field",
        "invalid_slot_identity",
    ],
)
def test_additional_target_config_is_strict_and_unique(mutation):
    config = _additional_targets()
    if mutation == "missing_slot":
        del config["additional-3"]
    elif mutation == "extra_slot":
        config["additional-4"] = config["additional-3"]
    elif mutation == "duplicate_identity":
        config["additional-2"]["account_selector"] = config["additional-1"]["account_selector"]
    elif mutation == "duplicate_target":
        config["additional-2"]["target_id"] = config["additional-1"]["target_id"]
    elif mutation == "duplicate_prefix":
        config["additional-2"]["report_prefix"] = config["additional-1"]["report_prefix"]
    elif mutation == "duplicate_prefix_with_slash":
        config["additional-2"]["report_prefix"] = config["additional-1"]["report_prefix"] + "/"
    elif mutation == "missing_field":
        del config["additional-1"]["runtime_revision"]
    elif mutation == "extra_field":
        config["additional-1"]["account_name"] = "must-not-be-accepted"
    else:
        config["additional-1"]["account_selector"] = ["default"]

    with pytest.raises(publisher._ProjectionError):
        publisher._additional_target_configs(json.dumps(config))


def test_additional_target_config_rejects_malformed_and_duplicate_json_keys():
    for raw in (
        "{broken",
        '{"additional-1":{},"additional-1":{},"additional-2":{},"additional-3":{}}',
    ):
        with pytest.raises(publisher._ProjectionError):
            publisher._additional_target_configs(raw)


def test_additional_target_preflight_rejects_primary_identity_collision(monkeypatch):
    config = _additional_targets()
    config["additional-1"]["account_selector"] = ["U00000001"]
    monkeypatch.setenv(
        publisher.IBKR_ACCOUNT_FACTS_ADDITIONAL_TARGETS_JSON_ENV,
        json.dumps(config),
    )
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_ACCOUNT_SELECTOR_JSON", '["U00000001"]')
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_TARGET_ID", "ibkr-primary")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_REPORT_PREFIX", "gs://example-private/ibkr/reports")

    with pytest.raises(publisher._ProjectionError):
        publisher.additional_target_environment("additional-2")


@pytest.mark.parametrize("failure", ["missing", "malformed", "duplicate_target", "invalid_slot"])
def test_additional_target_cli_fails_closed_before_gcs_or_post(monkeypatch, capsys, failure):
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_TARGET", "additional-1")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_REPORT_NAME", "20261001T125959Z.json")
    config = _additional_targets()
    if failure == "missing":
        monkeypatch.delenv(publisher.IBKR_ACCOUNT_FACTS_ADDITIONAL_TARGETS_JSON_ENV, raising=False)
    elif failure == "malformed":
        monkeypatch.setenv(publisher.IBKR_ACCOUNT_FACTS_ADDITIONAL_TARGETS_JSON_ENV, "{broken")
    else:
        if failure == "duplicate_target":
            config["additional-2"]["target_id"] = config["additional-1"]["target_id"]
        monkeypatch.setenv(
            publisher.IBKR_ACCOUNT_FACTS_ADDITIONAL_TARGETS_JSON_ENV,
            json.dumps(config),
        )
        if failure == "invalid_slot":
            monkeypatch.setenv("IBKR_ACCOUNT_FACTS_TARGET", "additional-4")
    monkeypatch.setattr(
        publisher,
        "_latest_report_uri",
        lambda **_kwargs: pytest.fail("invalid target config must stop before GCS listing"),
    )
    monkeypatch.setattr(
        publisher,
        "_named_report_uri",
        lambda **_kwargs: pytest.fail("invalid target config must stop before report selection"),
    )
    monkeypatch.setattr(
        publisher,
        "_load_gcs_report",
        lambda *_args, **_kwargs: pytest.fail("invalid target config must stop before GCS read"),
    )
    monkeypatch.setattr(
        publisher,
        "publish_ibkr_account_facts_history",
        lambda *_args, **_kwargs: pytest.fail("invalid target config must stop before POST"),
    )

    result = publisher.main()

    assert result == (0 if failure == "invalid_slot" else 1)
    output = capsys.readouterr().out.strip()
    assert output == (
        "skipped:target_disabled"
        if failure == "invalid_slot"
        else "skipped:target_config_unavailable"
        if failure == "missing"
        else "skipped:target_config_invalid"
    )
    assert "private-project" not in output


def test_projects_bound_ibkr_facts_and_keeps_legacy_receipt_unchanged():
    report = _report()
    history = _project(report)

    assert history["schema_version"] == "ibkr_account_snapshot_history.v1"
    assert history["snapshot_schema_version"] == "ibkr_account_snapshot.v1"
    assert history["account_ids"] == ["U00000001"]
    assert history["broker_reported_balances"] == [
        {"currency": "USD", "net_assets": "12345.6700"}
    ]
    assert history["cash"] == [
        {"currency": "USD", "cash_balance": "100.00", "source_tag": "$LEDGER-CashBalance"},
        {"currency": "HKD", "cash_balance": "-0.01", "source_tag": "CashBalance"},
    ]
    assert history["source_binding"]["kind"] == "deployment_runtime_account"
    assert "source_report_uri" not in history
    assert set(history) == {
        "schema_version", "snapshot_schema_version", "account_scope", "target_id",
        "source_binding", "observed_started_at", "observed_finished_at", "snapshot_atomic",
        "observation_date", "broker_reported_balances", "cash", "account_ids",
    }
    assert history["observed_started_at"] == "2026-09-30T01:00:01+00:00"
    assert history["observed_finished_at"] == "2026-09-30T01:00:01+00:00"
    assert report["runtime_release_receipt"] == {"attestation_state": "legacy_unattested"}


def test_binding_is_stable_for_amount_changes_and_changes_with_revision():
    first = _project(_report())
    changed_amounts = _report()
    changed_amounts["summary"]["account_facts"]["net_assets"] = "999"  # type: ignore[index]
    second = _project(changed_amounts)
    assert first["source_binding"] == second["source_binding"]

    changed_revision = _report()
    changed_revision["diagnostics"]["runtime_revision"] = "service-00370-1ab"  # type: ignore[index]
    third = _project(changed_revision)
    assert third["status"] == "skipped"
    assert third["reason"] == "runtime_target_mismatch"

    receiptless = _report()
    receiptless.pop("runtime_release_receipt")
    assert _project(receiptless)["schema_version"] == "ibkr_account_snapshot_history.v1"


def test_stable_binding_accepts_a_rolled_cloud_run_revision():
    legacy = _stable_project(_stable_report(), expected_runtime_revision="ibkr-svc-00000-old", stable_binding=False)
    assert legacy == {
        "status": "skipped",
        "reason": "runtime_target_mismatch",
        "mismatched_fields": ["runtime_revision"],
    }

    pinned_mismatch = _stable_project(_stable_report(), expected_runtime_revision="ibkr-svc-00000-old", stable_binding=True)
    assert pinned_mismatch == {
        "status": "skipped",
        "reason": "runtime_target_mismatch",
        "mismatched_fields": ["runtime_revision"],
    }

    missing_opt_in = _stable_project(
        _stable_report(), expected_runtime_revision="", stable_binding=True, allow_unpinned_revision=False,
    )
    assert missing_opt_in == {"status": "skipped", "reason": "expected_target_invalid"}

    history = _stable_project(_stable_report(), expected_runtime_revision="")
    assert history["schema_version"] == "ibkr_account_snapshot_history.v1"
    assert history["account_ids"] == ["U00000001"]
    assert history["source_binding"] == {
        "kind": "deployment_runtime_account",
        "status": "bound",
        "id": publisher._stable_bound_source_id(
            project_id="example-project",
            service_name="ibkr-svc",
            account_scope="live-primary",
            account_selector=("U00000001",),
            deployment_selector="live-primary",
        ),
    }


@pytest.mark.parametrize("field,value,mismatched", [
    ("project_id", "example-project-other", "project_id"),
    ("service_name", "ibkr-svc-other", "service_name"),
    ("account_scope", "paper", "account_scope"),
    ("deployment_selector", "paper", "deployment_selector"),
    ("account_selector", ["U00000002"], "account_selector"),
])
def test_stable_binding_keeps_other_identity_checks_strict(field, value, mismatched):
    report = _stable_report()
    if field == "account_selector":
        report["runtime_target"]["account_selector"] = value  # type: ignore[index]
    elif field == "deployment_selector":
        report["runtime_target"]["deployment_selector"] = value  # type: ignore[index]
    else:
        report[field] = value
    assert _stable_project(report) == {
        "status": "skipped",
        "reason": "runtime_target_mismatch",
        "mismatched_fields": [mismatched],
    }


@pytest.mark.parametrize("revision", [None, "", "runtime-revision-001", "other-svc-00001-abc"])
def test_stable_binding_still_requires_a_valid_service_revision(revision):
    report = _stable_report()
    report["diagnostics"] = {"runtime_revision": revision}
    assert _stable_project(report) == {
        "status": "skipped",
        "reason": "runtime_target_mismatch",
        "mismatched_fields": ["runtime_revision"],
    }


def test_stable_binding_still_requires_the_receipt_to_match_the_actual_revision():
    report = _stable_report()
    report["runtime_release_receipt"] = {"runtime_revision": "ibkr-svc-00000-old"}
    assert _stable_project(report) == {
        "status": "skipped",
        "reason": "runtime_target_mismatch",
        "mismatched_fields": ["runtime_release_receipt.runtime_revision"],
    }

    report["runtime_release_receipt"] = {"runtime_revision": "ibkr-svc-00001-abc"}
    assert _stable_project(report)["schema_version"] == "ibkr_account_snapshot_history.v1"


def test_projection_fails_closed_on_scope_identity_and_selector_mismatch():
    mismatched_identity = _report()
    mismatched_identity["summary"]["account_facts"]["account_ids"] = ["U999"]  # type: ignore[index]
    assert _project(mismatched_identity) == {"status": "skipped", "reason": "account_identity_mismatch"}

    default_selector = _report()
    default_selector["runtime_target"]["account_selector"] = ["default"]  # type: ignore[index]
    result = project_ibkr_account_facts_history(
        default_selector,
        target_id="ibkr-primary",
        expected_report_prefix="gs://qsl-runtime-reports/ibkr",
        source_report_uri="gs://qsl-runtime-reports/ibkr/report-1.json",
        expected_project_id="example-project",
        expected_service_name="ibkr-primary-service",
        expected_runtime_revision="runtime-revision-001",
        expected_account_scope="live-primary",
        expected_account_selector=["default"],
        expected_deployment_selector="live-primary",
    )
    assert result == {"status": "skipped", "reason": "expected_target_invalid"}


def test_projection_rejects_invalid_observation_provenance_and_duplicate_cash():
    naive_time = _report()
    naive_time["started_at"] = "2026-09-30T01:00:00"
    assert _project(naive_time) == {"status": "skipped", "reason": "observation_invalid"}

    out_of_prefix = project_ibkr_account_facts_history(
        _report(),
        target_id="ibkr-primary",
        expected_report_prefix="gs://qsl-runtime-reports/ibkr",
        source_report_uri="gs://other-bucket/ibkr/report-1.json",
        expected_project_id="example-project",
        expected_service_name="ibkr-primary-service",
        expected_runtime_revision="runtime-revision-001",
        expected_account_scope="live-primary",
        expected_account_selector=["U00000001"],
        expected_deployment_selector="live-primary",
    )
    assert out_of_prefix == {"status": "skipped", "reason": "report_provenance_invalid"}

    duplicates = _report()
    duplicates["summary"]["account_facts"]["cash"].append(  # type: ignore[index]
        {"currency": "USD", "cash_balance": "1", "source_tag": "CashBalance"}
    )
    assert _project(duplicates) == {"status": "skipped", "reason": "account_facts_invalid"}


def test_projection_requires_revision_and_preserves_null_assets():
    missing_revision = _report()
    missing_revision["diagnostics"]["runtime_revision"] = None  # type: ignore[index]
    assert _project(missing_revision) == {
        "status": "skipped", "reason": "runtime_target_mismatch", "mismatched_fields": ["runtime_revision"]
    }

    unavailable_assets = _report()
    unavailable_assets["summary"]["account_facts"]["net_assets"] = None  # type: ignore[index]
    result = _project(unavailable_assets)
    assert result["broker_reported_balances"] == [{"currency": "USD", "net_assets": None}]


def test_projection_enforces_native_account_cash_tags_and_amount_precision():
    invalid_id = _report()
    invalid_id["summary"]["account_facts"]["account_ids"] = ["ACCT1"]  # type: ignore[index]
    assert _project(invalid_id) == {"status": "skipped", "reason": "account_identity_mismatch"}

    invalid_tag = _report()
    invalid_tag["summary"]["account_facts"]["cash"][0]["source_tag"] = "TotalCashValue"  # type: ignore[index]
    assert _project(invalid_tag) == {"status": "skipped", "reason": "account_facts_invalid"}

    excessive_scale = _report()
    excessive_scale["summary"]["account_facts"]["cash"][0]["cash_balance"] = "0.000000001"  # type: ignore[index]
    assert _project(excessive_scale) == {"status": "skipped", "reason": "account_facts_invalid"}


def test_projection_rejects_snapshot_observation_outside_report_interval():
    report = _report()
    report["summary"]["account_facts"]["observed_at"] = "2026-09-30T00:59:59Z"  # type: ignore[index]
    assert _project(report) == {"status": "skipped", "reason": "observation_invalid"}

    padded_selector = _report()
    padded_selector["runtime_target"]["account_selector"] = [" U00000001"]  # type: ignore[index]
    assert _project(padded_selector) == {
        "status": "skipped", "reason": "runtime_target_mismatch", "mismatched_fields": ["account_selector"]
    }


def test_publisher_posts_once_with_fresh_projected_payload_and_dedicated_token(monkeypatch):
    observed = {}

    class Response:
        status = 201

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, _limit):
            return b'{"ok":true,"stored":true,"unchanged":false}'

    class Opener:
        def open(self, request, *, timeout):
            observed["request"] = request
            observed["timeout"] = timeout
            return Response()

    monkeypatch.setattr(publisher, "build_opener", lambda *_args: Opener())
    result = publisher.publish_ibkr_account_facts_history(
        _report(),
        now=datetime(2026, 9, 30, 1, 40, 1, tzinfo=timezone.utc),
        source_report_uri="gs://qsl-runtime-reports/ibkr/report-1.json",
        sync_url=publisher.IBKR_ACCOUNT_FACTS_SYNC_URL,
        sync_token="dedicated-test-token",
        target_id="ibkr-primary",
        expected_report_prefix="gs://qsl-runtime-reports/ibkr",
        expected_project_id="example-project",
        expected_service_name="ibkr-primary-service",
        expected_runtime_revision="runtime-revision-001",
        expected_account_scope="live-primary",
        expected_account_selector=["U00000001"],
        expected_deployment_selector="live-primary",
    )
    assert result == {"status": "published"}
    request = observed["request"]
    assert request.get_method() == "POST"
    assert request.get_header("Authorization") == "Bearer dedicated-test-token"
    assert request.get_header("User-agent") == publisher.IBKR_ACCOUNT_FACTS_USER_AGENT
    assert json.loads(request.data)["account_ids"] == ["U00000001"]
    assert observed["timeout"] == 15


@pytest.mark.parametrize("response,expected_status,expected_timestamp", [
    ({"ok": True, "stored": True, "unchanged": False, "observed_finished_at": "2026-09-30T01:00:01Z"}, "published", True),
    ({"ok": True, "stored": True, "unchanged": False, "observed_finished_at": "2026-09-30T01:00:02Z"}, "published", False),
    ({"ok": False, "stored": False, "unchanged": False, "observed_finished_at": "2026-09-30T01:00:01Z"}, "skipped", False),
    ({"ok": True, "stored": True, "unchanged": True, "observed_finished_at": "2026-09-30T01:00:01Z"}, "unchanged", False),
])
def test_published_receipt_only_reports_matching_receiver_time(monkeypatch, capsys, response, expected_status, expected_timestamp):
    requests = []

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, _limit):
            return json.dumps(response).encode()

    class Opener:
        def open(self, request, *, timeout):
            requests.append(request)
            return Response()

    monkeypatch.setattr(publisher, "build_opener", lambda *_args: Opener())
    result = publisher.publish_ibkr_account_facts_history(
        _report(), now=datetime(2026, 9, 30, 1, 1, tzinfo=timezone.utc), **_observability_publish_args(),
    )
    publisher._print_cli_result(result)
    output = capsys.readouterr().out
    assert result["status"] == expected_status
    assert len(requests) == 1
    assert ("published_observed_finished_at" in output) is expected_timestamp
    if expected_timestamp:
        assert json.loads(output.splitlines()[1]) == {"published_observed_finished_at": "2026-09-30T01:00:01Z"}
    for private in ("TOKEN_CANARY", "U00000001", "gs://", "12345.6700", "ibkr-primary"):
        assert private not in output


def test_publisher_accepts_36_hour_boundary_and_rejects_older_or_future_without_http(monkeypatch):
    observed_requests = []

    class Response:
        status = 201

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, _limit):
            return b'{"ok":true,"stored":true,"unchanged":false}'

    class Opener:
        def open(self, request, *, timeout):
            observed_requests.append((request, timeout))
            return Response()

    monkeypatch.setattr(publisher, "build_opener", lambda *_args: Opener())
    args = {
        "source_report_uri": "gs://qsl-runtime-reports/ibkr/report-1.json",
        "sync_url": publisher.IBKR_ACCOUNT_FACTS_SYNC_URL,
        "sync_token": "dedicated-test-token",
        "target_id": "ibkr-primary",
        "expected_report_prefix": "gs://qsl-runtime-reports/ibkr",
        "expected_project_id": "example-project",
        "expected_service_name": "ibkr-primary-service",
        "expected_runtime_revision": "runtime-revision-001",
        "expected_account_scope": "live-primary",
        "expected_account_selector": ["U00000001"],
        "expected_deployment_selector": "live-primary",
    }
    boundary = publisher.publish_ibkr_account_facts_history(
        _report(), now=datetime(2026, 10, 1, 13, 0, 1, tzinfo=timezone.utc), **args
    )
    assert boundary == {"status": "published"}
    assert len(observed_requests) == 1
    assert observed_requests[0][1] == 15

    older = publisher.publish_ibkr_account_facts_history(
        _report(), now=datetime(2026, 10, 1, 13, 0, 2, tzinfo=timezone.utc), **args
    )
    assert older == {
        "status": "skipped", "reason": "observation_stale",
        "age_seconds": 129601.0, "direction": "too_old",
    }

    future = _report()
    future_facts = future["summary"]["account_facts"]  # type: ignore[index]
    future_facts["observed_at"] = "2026-09-30T01:06:01Z"  # type: ignore[index]
    future["started_at"] = "2026-09-30T01:06:00Z"
    future["finished_at"] = "2026-09-30T01:06:02Z"
    future_observation = publisher.publish_ibkr_account_facts_history(
        future, now=datetime(2026, 9, 30, 1, 0, 1, tzinfo=timezone.utc), **args
    )
    assert future_observation == {
        "status": "skipped", "reason": "observation_stale",
        "age_seconds": -360.0, "direction": "future",
    }

    missing_facts = _report()
    missing_facts["summary"].pop("account_facts")  # type: ignore[union-attr]
    missing = publisher.publish_ibkr_account_facts_history(
        missing_facts, now=datetime(2026, 9, 30, 1, 1, 30, tzinfo=timezone.utc), **args
    )
    assert missing == {"status": "skipped", "reason": "account_facts_invalid"}
    assert len(observed_requests) == 1

    wrong_endpoint = publisher.publish_ibkr_account_facts_history(
        _report(),
        now=datetime(2026, 9, 30, 1, 1, 30, tzinfo=timezone.utc),
        **{**args, "sync_url": "https://attacker.example/api/account-facts/sync"},
    )
    assert wrong_endpoint == {"status": "skipped", "reason": "publish_target_invalid"}


def test_publisher_reports_unchanged_observation_without_claiming_refresh(monkeypatch):
    observed = {"calls": 0}

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, _limit):
            return b'{"ok":true,"stored":true,"unchanged":true}'

    class Opener:
        def open(self, *_args, **_kwargs):
            observed["calls"] += 1
            return Response()

    monkeypatch.setattr(publisher, "build_opener", lambda *_args: Opener())
    result = publisher.publish_ibkr_account_facts_history(
        _report(),
        now=datetime(2026, 9, 30, 1, 1, 30, tzinfo=timezone.utc),
        source_report_uri="gs://example-private/ibkr/report-1.json",
        sync_url=publisher.IBKR_ACCOUNT_FACTS_SYNC_URL,
        sync_token="dedicated-test-token",
        target_id="ibkr-primary",
        expected_report_prefix="gs://example-private/ibkr",
        expected_project_id="example-project",
        expected_service_name="ibkr-primary-service",
        expected_runtime_revision="runtime-revision-001",
        expected_account_scope="live-primary",
        expected_account_selector=["U00000001"],
        expected_deployment_selector="live-primary",
    )
    assert result == {"status": "unchanged", "reason": "observation_unchanged"}
    assert observed["calls"] == 1


@pytest.mark.parametrize(
    ("status", "body_error", "expected_error"),
    [
        (401, "account_facts_sync_token_invalid", "account_facts_sync_token_invalid"),
        (409, "account_facts_bindings_missing", "account_facts_bindings_missing"),
        (409, "account_facts_binding_unmatched", "account_facts_binding_unmatched"),
        (409, "duplicate_account_facts_binding", "duplicate_account_facts_binding"),
        (409, "account_facts_platform_unsupported", "account_facts_platform_unsupported"),
        (409, "external_flow_disabled", "external_flow_disabled"),
        (503, "account_facts_store_unavailable", "account_facts_store_unavailable"),
        (409, "UNAPPROVED_ERROR_SENTINEL", "unknown"),
    ],
)
def test_publisher_retains_http_status_and_allowlisted_qrs_error_without_retry(
    monkeypatch, status, body_error, expected_error
):
    observed = {"calls": 0}

    class Opener:
        def open(self, request, *, timeout):
            observed["calls"] += 1
            raise HTTPError(
                request.full_url,
                status,
                "private response text",
                {},
                BytesIO(json.dumps({"error": body_error}).encode()),
            )

    monkeypatch.setattr(publisher, "build_opener", lambda *_args: Opener())
    result = publisher.publish_ibkr_account_facts_history(
        _report(),
        now=datetime(2026, 9, 30, 1, 1, 30, tzinfo=timezone.utc),
        source_report_uri="gs://qsl-runtime-reports/ibkr/report-1.json",
        sync_url=publisher.IBKR_ACCOUNT_FACTS_SYNC_URL,
        sync_token="dedicated-test-token",
        target_id="ibkr-primary",
        expected_report_prefix="gs://qsl-runtime-reports/ibkr",
        expected_project_id="example-project",
        expected_service_name="ibkr-primary-service",
        expected_runtime_revision="runtime-revision-001",
        expected_account_scope="live-primary",
        expected_account_selector=["U00000001"],
        expected_deployment_selector="live-primary",
    )

    assert result == {
        "status": "skipped",
        "reason": "publish_failed",
        "diagnostics": {
            "stage": "http_response",
            "category": "http_error",
            "http_status": status,
            "qrs_error_code": expected_error,
            "outcome": "unknown",
        },
    }
    assert observed["calls"] == 1


@pytest.mark.parametrize(
    ("error", "category", "stage"),
    [
        (TimeoutError("TIMEOUT_SENTINEL"), "timeout", "request"),
        (URLError("URL_REASON_SENTINEL"), "url_error", "request"),
        (RuntimeError("UNKNOWN_TRANSPORT_SENTINEL"), "unknown", "unknown"),
    ],
)
def test_publisher_marks_transport_outcome_unknown_without_exposing_exception(
    monkeypatch, error, category, stage
):
    class Opener:
        def open(self, *_args, **_kwargs):
            raise error

    monkeypatch.setattr(publisher, "build_opener", lambda *_args: Opener())
    result = publisher.publish_ibkr_account_facts_history(
        _report(),
        now=datetime(2026, 9, 30, 1, 1, 30, tzinfo=timezone.utc),
        source_report_uri="gs://qsl-runtime-reports/ibkr/report-1.json",
        sync_url=publisher.IBKR_ACCOUNT_FACTS_SYNC_URL,
        sync_token="dedicated-test-token",
        target_id="ibkr-primary",
        expected_report_prefix="gs://qsl-runtime-reports/ibkr",
        expected_project_id="example-project",
        expected_service_name="ibkr-primary-service",
        expected_runtime_revision="runtime-revision-001",
        expected_account_scope="live-primary",
        expected_account_selector=["U00000001"],
        expected_deployment_selector="live-primary",
    )

    assert result == {
        "status": "skipped",
        "reason": "publish_failed",
        "diagnostics": {
            "stage": stage,
            "category": category,
            "http_status": None,
            "qrs_error_code": "unknown",
            "outcome": "unknown",
        },
    }
    assert "SENTINEL" not in repr(result)


def test_cli_prints_allowlisted_http_diagnostics_without_private_response_data(
    monkeypatch, capsys
):
    now = datetime(2026, 9, 30, 1, 1, 30, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is not None else now.replace(tzinfo=None)

    class Opener:
        def open(self, request, *, timeout):
            raise HTTPError(
                "https://endpoint.invalid/URL_SENTINEL",
                503,
                "MESSAGE_SENTINEL",
                {"X-Debug": "HEADER_SENTINEL"},
                BytesIO(
                    b'{"error":"account_facts_store_unavailable",'
                    b'"debug":"BODY_SENTINEL"}'
                ),
            )

    monkeypatch.setattr(publisher, "datetime", FrozenDateTime)
    report = _report()
    report["project_id"] = "example-project"
    monkeypatch.setattr(
        publisher,
        "_latest_report_uri",
        lambda **_kwargs: (
            "gs://example-private/execution-reports/interactive_brokers/"
            "example-profile/live-primary/2026-09/20260930T010000Z.json"
        ),
    )
    monkeypatch.setattr(publisher, "_load_gcs_report", lambda *_args, **_kwargs: report)
    monkeypatch.setattr(publisher, "build_opener", lambda *_args: Opener())
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_TARGET", publisher.IBKR_ACCOUNT_FACTS_PRIMARY_TARGET)
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_REPORT_PREFIX", "gs://example-private/execution-reports/interactive_brokers/example-profile/live-primary")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_TARGET_ID", "ibkr-primary")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_PROJECT_ID", "example-project")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_SERVICE_NAME", "ibkr-primary-service")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_RUNTIME_REVISION", "runtime-revision-001")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_ACCOUNT_SCOPE", "live-primary")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_ACCOUNT_SELECTOR_JSON", '["U00000001"]')
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_DEPLOYMENT_SELECTOR", "live-primary")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_SYNC_URL", publisher.IBKR_ACCOUNT_FACTS_SYNC_URL)
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_SYNC_TOKEN", "TOKEN_SENTINEL")

    assert publisher.main() == 1
    output = capsys.readouterr().out
    assert output.strip() == (
        "skipped:publish_failed:stage=http_response:category=http_error:"
        "http_status=503:qrs_error_code=account_facts_store_unavailable:outcome=unknown"
    )
    for sentinel in (
        "URL_SENTINEL", "MESSAGE_SENTINEL", "HEADER_SENTINEL", "BODY_SENTINEL", "TOKEN_SENTINEL"
    ):
        assert sentinel not in output


def test_default_cli_target_makes_no_api_or_report_calls(monkeypatch, capsys):
    monkeypatch.delenv("IBKR_ACCOUNT_FACTS_TARGET", raising=False)
    monkeypatch.setattr(
        publisher,
        "build_opener",
        lambda *_args: (_ for _ in ()).throw(AssertionError("must not call API")),
    )
    monkeypatch.setattr(
        publisher,
        "_latest_report_uri",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("must not list GCS")),
    )
    monkeypatch.setattr(
        publisher,
        "_load_gcs_report",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not read GCS")),
    )

    assert publisher.main() == 0
    assert capsys.readouterr().out.strip() == "skipped:target_disabled"


def test_ingress_diagnostic_posts_fixed_empty_body_once_without_gcs(monkeypatch, capsys):
    observed = {"calls": 0}

    class Response:
        status = 400

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, limit):
            observed["read_limit"] = limit
            return b'{"error":"invalid_account_facts_history"}'

    class Opener:
        def open(self, request, *, timeout):
            observed["calls"] += 1
            observed["request"] = request
            observed["timeout"] = timeout
            return Response()

    monkeypatch.setattr(publisher, "build_opener", lambda *_args: Opener())
    monkeypatch.setattr(
        publisher,
        "_latest_report_uri",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("diagnostic must not list GCS")),
    )
    monkeypatch.setattr(
        publisher,
        "_load_gcs_report",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("diagnostic must not read GCS")),
    )
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_TARGET", publisher.IBKR_ACCOUNT_FACTS_INGRESS_DIAGNOSTIC_TARGET)
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_SYNC_TOKEN", "TOKEN_SENTINEL")
    monkeypatch.delenv("IBKR_ACCOUNT_FACTS_SYNC_URL", raising=False)

    assert publisher.main() == 0
    output = capsys.readouterr().out
    assert output.strip() == (
        "verified:ingress_authentication_and_schema_rejection_verified:"
        "stage=http_response:category=http_status:http_status=400:"
        "qrs_error_code=invalid_account_facts_history:outcome=rejected_before_storage"
    )
    request = observed["request"]
    assert request.full_url == publisher.IBKR_ACCOUNT_FACTS_SYNC_URL
    assert request.data == b"{}"
    assert request.get_method() == "POST"
    assert request.get_header("Authorization") == "Bearer TOKEN_SENTINEL"
    assert request.get_header("User-agent") == publisher.IBKR_ACCOUNT_FACTS_USER_AGENT
    assert request.get_header("Content-type") == "application/json"
    assert observed["calls"] == 1
    assert observed["timeout"] == 15
    assert "TOKEN_SENTINEL" not in output


@pytest.mark.parametrize(
    ("response_status", "body_error", "exception", "expected_status", "expected_reason", "expected_code"),
    [
        (None, "account_facts_sync_token_invalid", None, "skipped", "ingress_diagnostic_unverified", "account_facts_sync_token_invalid"),
        (None, "invalid_account_facts_history", None, "verified", "ingress_authentication_and_schema_rejection_verified", "invalid_account_facts_history"),
        (None, "UNSAFE_ERROR_SENTINEL", None, "skipped", "ingress_diagnostic_unverified", "unknown"),
        (200, None, None, "skipped", "ingress_diagnostic_unverified", "unknown"),
        (None, None, TimeoutError("TIMEOUT_SENTINEL"), "skipped", "ingress_diagnostic_unverified", "unknown"),
    ],
)
def test_ingress_diagnostic_verifies_only_exact_qrs_schema_rejection(
    monkeypatch, response_status, body_error, exception, expected_status, expected_reason, expected_code
):
    class Response:
        status = response_status

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, _limit):
            return json.dumps({"error": body_error}).encode() if body_error else b""

    class Opener:
        def open(self, request, *, timeout):
            assert request.data == b"{}"
            if exception is not None:
                raise exception
            if response_status is None:
                raise HTTPError(
                    request.full_url,
                    400 if body_error != "account_facts_sync_token_invalid" else 401,
                    "private response message",
                    {},
                    BytesIO(json.dumps({"error": body_error}).encode()),
                )
            return Response()

    monkeypatch.setattr(publisher, "build_opener", lambda *_args: Opener())
    result = publisher.diagnose_account_facts_ingress(sync_token="diagnostic-token")
    assert result["status"] == expected_status
    assert result["reason"] == expected_reason
    assert result["diagnostics"]["qrs_error_code"] == expected_code
    assert result["diagnostics"]["outcome"] == (
        "rejected_before_storage" if expected_status == "verified" else "unknown"
    )
    assert "SENTINEL" not in repr(result)


def test_ingress_diagnostic_rejects_missing_token_without_api_call(monkeypatch):
    monkeypatch.setattr(
        publisher,
        "build_opener",
        lambda *_args: (_ for _ in ()).throw(AssertionError("must not call API")),
    )
    assert publisher.diagnose_account_facts_ingress(sync_token="") == {
        "status": "skipped",
        "reason": "publish_auth_unavailable",
    }


def test_ingress_diagnostic_does_not_follow_redirect(monkeypatch):
    observed = {"calls": 0}

    class Opener:
        def open(self, request, *, timeout):
            observed["calls"] += 1
            raise HTTPError(
                request.full_url,
                302,
                "redirect response",
                {"Location": "https://other.example/redirect"},
                BytesIO(b'{"error":"invalid_account_facts_history"}'),
            )

    def build_opener(handler):
        assert isinstance(handler, publisher._NoRedirect)
        return Opener()

    monkeypatch.setattr(publisher, "build_opener", build_opener)
    result = publisher.diagnose_account_facts_ingress(sync_token="diagnostic-token")
    assert result["status"] == "skipped"
    assert result["diagnostics"] == {
        "stage": "http_response",
        "category": "http_error",
        "http_status": 302,
        "qrs_error_code": "invalid_account_facts_history",
        "outcome": "unknown",
    }
    assert observed["calls"] == 1


def test_ingress_diagnostic_cli_redacts_http_exception(monkeypatch, capsys):
    class Opener:
        def open(self, *_args, **_kwargs):
            raise HTTPError(
                "https://endpoint.invalid/URL_SENTINEL",
                401,
                "MESSAGE_SENTINEL",
                {"X-Debug": "HEADER_SENTINEL"},
                BytesIO(
                    b'{"error":"account_facts_sync_token_invalid",'
                    b'"debug":"BODY_SENTINEL"}'
                ),
            )

    monkeypatch.setattr(publisher, "build_opener", lambda *_args: Opener())
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_TARGET", publisher.IBKR_ACCOUNT_FACTS_INGRESS_DIAGNOSTIC_TARGET)
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_SYNC_TOKEN", "TOKEN_SENTINEL")

    assert publisher.main() == 1
    output = capsys.readouterr().out
    assert output.strip() == (
        "skipped:ingress_diagnostic_unverified:stage=http_response:category=http_error:"
        "http_status=401:qrs_error_code=account_facts_sync_token_invalid:outcome=unknown"
    )
    for sentinel in (
        "URL_SENTINEL", "MESSAGE_SENTINEL", "HEADER_SENTINEL", "BODY_SENTINEL", "TOKEN_SENTINEL"
    ):
        assert sentinel not in output


def test_workflow_ingress_diagnostic_is_manual_and_isolated_from_heartbeat():
    workflow = Path(__file__).parents[1] / ".github/workflows/execution-report-heartbeat.yml"
    source = workflow.read_text()
    assert "default: disabled" in source
    assert "- ingress-diagnostic" in source
    assert "inputs.account_facts_target != 'ingress-diagnostic'" in source
    diagnostic_job = source.split("  account-facts-ingress-diagnostic:", 1)[1]
    assert "inputs.account_facts_target == 'ingress-diagnostic'" in diagnostic_job
    assert "contents: read" in diagnostic_job
    assert "id-token: write" not in diagnostic_job
    assert "google-github-actions" not in diagnostic_job
    assert "setup-uv" not in diagnostic_job
    assert "uv sync" not in diagnostic_job
    assert "GCP_" not in diagnostic_job
    assert "RUNTIME_HEARTBEAT_" not in diagnostic_job
    assert "IBKR_ACCOUNT_FACTS_SYNC_TOKEN: ${{ secrets.IBKR_ACCOUNT_FACTS_SYNC_TOKEN }}" in diagnostic_job
    diagnostic_step = diagnostic_job.split(
        "      - name: Send one fixed account-facts ingress diagnostic\n", 1
    )[1]
    command = diagnostic_step.split("        run: ", 1)[1].splitlines()[0]
    process = subprocess.run(
        [sys.executable, "-S", *command.split()[1:]],
        cwd=workflow.parents[2],
        env={
            "IBKR_ACCOUNT_FACTS_TARGET": "ingress-diagnostic",
            "QSL_CONSOLE_BASE_URL": "https://example.invalid",
        },
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert process.returncode == 1
    assert process.stdout.strip() == "skipped:publish_auth_unavailable"
    assert process.stderr == ""


def test_workflow_scheduled_publisher_is_independent_and_single_target():
    workflow = Path(__file__).parents[1] / ".github/workflows/execution-report-heartbeat.yml"
    source = workflow.read_text()
    assert "- primary-live" in source
    assert "Publish one validated report" not in source.split("  heartbeat:", 1)[1].split("  account-facts-publisher:", 1)[0]
    publisher_job = source.split("  account-facts-publisher:", 1)[1].split("  paused-refresh-preflight:", 1)[0]
    assert "target: ${{ fromJSON(" in publisher_job
    assert "fail-fast: false" in publisher_job
    assert "github.event_name == 'schedule'" in publisher_job
    assert "vars.IBKR_ACCOUNT_FACTS_ADDITIONAL_DAILY_ENABLED == 'true'" in publisher_job
    assert "vars.IBKR_ACCOUNT_FACTS_REMAINING_DAILY_ENABLED == 'true'" in publisher_job
    assert "IBKR_ACCOUNT_FACTS_ACCOUNT_SELECTOR_JSON: ${{ secrets.IBKR_ACCOUNT_FACTS_ACCOUNT_SELECTOR_JSON }}" in publisher_job
    assert "IBKR_ACCOUNT_FACTS_REPORT_PREFIX: ${{ secrets.IBKR_ACCOUNT_FACTS_REPORT_PREFIX }}" in publisher_job
    assert "IBKR_ACCOUNT_FACTS_TARGET_ID: ${{ secrets.IBKR_ACCOUNT_FACTS_TARGET_ID }}" in publisher_job
    assert "IBKR_ACCOUNT_FACTS_ADDITIONAL_TARGETS_JSON: ${{ secrets.IBKR_ACCOUNT_FACTS_ADDITIONAL_TARGETS_JSON }}" in publisher_job
    assert "IBKR_ACCOUNT_FACTS_TARGET: ${{ matrix.target }}" in publisher_job
    assert "format('[\"{0}\"]', inputs.account_facts_target || 'primary-live')" in publisher_job
    assert "id-token: write" in publisher_job
    assert "IBKR_ACCOUNT_FACTS_REPORT_NAME: ${{ inputs.account_facts_report_name }}" in publisher_job


def _publisher_job_environment(target: str = "primary-live") -> dict[str, str]:
    workflow = Path(__file__).parents[1] / ".github/workflows/execution-report-heartbeat.yml"
    source = workflow.read_text(encoding="utf-8")
    job = source.split("  account-facts-publisher:", 1)[1].split(
        "\n  paused-refresh-preflight:", 1
    )[0]
    env_block = job.split("\n    env:\n", 1)[1].split("\n    steps:", 1)[0]
    placeholders = {
        ("secrets", "IBKR_ACCOUNT_FACTS_PROJECT_ID"): "example-project",
        ("secrets", "GCP_WORKLOAD_IDENTITY_PROVIDER"): "projects/123456789012/locations/global/workloadIdentityPools/github-actions/providers/github-main",
        ("secrets", "IBKR_ACCOUNT_FACTS_REPORT_PREFIX"): "gs://example-private/ibkr/reports",
        ("secrets", "IBKR_ACCOUNT_FACTS_TARGET_ID"): "ibkr-example",
        ("secrets", "IBKR_ACCOUNT_FACTS_SERVICE_NAME"): "example-ibkr-service",
        ("secrets", "IBKR_ACCOUNT_FACTS_RUNTIME_REVISION"): "example-revision",
        ("secrets", "IBKR_ACCOUNT_FACTS_ACCOUNT_SCOPE"): "live-example",
        ("secrets", "IBKR_ACCOUNT_FACTS_ACCOUNT_SELECTOR_JSON"): '["U00000001"]',
        ("secrets", "IBKR_ACCOUNT_FACTS_DEPLOYMENT_SELECTOR"): "live-example",
        ("vars", "IBKR_ACCOUNT_FACTS_SYNC_URL"): publisher.IBKR_ACCOUNT_FACTS_SYNC_URL,
        ("secrets", "IBKR_DEPLOY_SERVICE_ACCOUNT"): "deploy@example-project.iam.gserviceaccount.com",
        ("vars", "CLOUD_RUN_REGION"): "synthetic-region",
        ("vars", "IBKR_ACCOUNT_FACTS_ADDITIONAL_DAILY_ENABLED"): "false",
        ("secrets", "IBKR_ACCOUNT_FACTS_SYNC_TOKEN"): "synthetic-sync-token",
        ("inputs", "account_facts_report_name"): "",
    }
    environment: dict[str, str] = {}
    for line in env_block.splitlines():
        match = re.fullmatch(r"      ([A-Z0-9_]+):\s*(.*?)\s*", line)
        if match is None:
            continue
        key, raw_value = match.groups()
        expression = re.fullmatch(r"\$\{\{\s*(secrets|vars|inputs)\.([A-Za-z0-9_]+)\s*\}\}", raw_value)
        if expression:
            source_name, name = expression.groups()
            if (source_name, name) not in placeholders:
                raise AssertionError(f"unmapped workflow input: {source_name}.{name}")
            value = placeholders[source_name, name]
        elif raw_value == "${{ matrix.target }}":
            value = target
        elif raw_value == "${{ (matrix.target == 'primary-live' || matrix.target == 'additional-1' || matrix.target == 'additional-2' || matrix.target == 'additional-3') && 'true' || 'false' }}":
            value = "true" if target in {"primary-live", "additional-1", "additional-2", "additional-3"} else "false"
        elif "matrix.target == 'additional-1'" in raw_value and "secrets.IBKR_ACCOUNT_FACTS_ADDITIONAL_TARGETS_JSON" in raw_value:
            value = json.dumps(_additional_targets()) if target.startswith("additional-") else ""
        else:
            value = raw_value.strip("'\"")
        environment[key] = value
    return environment


@pytest.mark.parametrize("target", ["primary-live", "additional-1", "additional-2", "additional-3", "unsupported"])
def test_workflow_publishes_broker_positions_only_for_qualified_inventory_targets(target):
    environment = _publisher_job_environment(target)
    assert environment["IBKR_ACCOUNT_FACTS_INCLUDE_POSITIONS"] == (
        "true" if target in {"primary-live", "additional-1", "additional-2", "additional-3"} else "false"
    )


def test_workflow_exports_publisher_project_and_main_runs_with_only_exported_env():
    environment = _publisher_job_environment()
    assert "IBKR_ACCOUNT_FACTS_PROJECT_ID" in environment

    child = r'''
import contextlib, io, json, os
from datetime import datetime, timedelta, timezone
import scripts.publish_account_facts_from_report as publisher

prefix = os.environ["IBKR_ACCOUNT_FACTS_REPORT_PREFIX"]
now = datetime.now(timezone.utc)
observed = now - timedelta(seconds=30)
selector = json.loads(os.environ["IBKR_ACCOUNT_FACTS_ACCOUNT_SELECTOR_JSON"])
uri = f"{prefix.rstrip('/')}/{now:%Y-%m}/{now:%Y%m%dT%H%M%SZ}.json"
report = {
    "schema_version": "runtime_report.v1",
    "platform": "interactive_brokers",
    "deploy_target": "cloud_run",
    "project_id": os.environ["IBKR_ACCOUNT_FACTS_PROJECT_ID"],
    "service_name": os.environ["IBKR_ACCOUNT_FACTS_SERVICE_NAME"],
    "account_scope": os.environ["IBKR_ACCOUNT_FACTS_ACCOUNT_SCOPE"],
    "runtime_target": {
        "account_selector": selector,
        "deployment_selector": os.environ["IBKR_ACCOUNT_FACTS_DEPLOYMENT_SELECTOR"],
    },
    "diagnostics": {"runtime_revision": os.environ["IBKR_ACCOUNT_FACTS_RUNTIME_REVISION"]},
    "runtime_release_receipt": {"attestation_state": "legacy_unattested"},
    "started_at": (observed - timedelta(seconds=1)).isoformat().replace("+00:00", "Z"),
    "finished_at": now.isoformat().replace("+00:00", "Z"),
    "summary": {"account_facts": {
        "schema_version": "ibkr_account_snapshot.v1",
        "account_ids": selector,
        "currency": "USD",
        "observed_at": observed.isoformat().replace("+00:00", "Z"),
        "net_assets": "123.45",
        "cash": [{"currency": "USD", "cash_balance": "12.34", "source_tag": "CashBalance"}],
    }},
}
calls = {"listing": 0, "report": 0, "post": 0}
def latest_report_uri(*, prefix, project_id, now):
    calls["listing"] += 1
    assert project_id == os.environ["IBKR_ACCOUNT_FACTS_PROJECT_ID"]
    return uri
def load_report(requested_uri, *, project_id):
    calls["report"] += 1
    assert requested_uri == uri
    assert project_id == os.environ["IBKR_ACCOUNT_FACTS_PROJECT_ID"]
    return report
class Response:
    status = 200
    def __enter__(self): return self
    def __exit__(self, *_args): return False
    def read(self, _limit=-1): return b'{"ok":true,"stored":true,"unchanged":false}'
class Opener:
    def open(self, request, *, timeout):
        calls["post"] += 1
        assert request.method == "POST" and timeout == 15
        return Response()
publisher._latest_report_uri = latest_report_uri
publisher._load_gcs_report = load_report
publisher.build_opener = lambda *_args: Opener()
captured = io.StringIO()
with contextlib.redirect_stdout(captured):
    returncode = publisher.main()
print(json.dumps({"returncode": returncode, "cli": captured.getvalue().strip(), "calls": calls}))
'''
    result = subprocess.run(
        [sys.executable, "-c", child],
        cwd=Path(__file__).parents[1],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    outcome = json.loads(result.stdout)
    assert outcome == {
        "returncode": 0,
        "cli": "published:unknown",
        "calls": {"listing": 1, "report": 1, "post": 1},
    }


@pytest.mark.parametrize("target,index", [("additional-1", 1), ("additional-2", 2), ("additional-3", 3)])
def test_additional_target_runs_in_isolated_steps_with_one_private_publish(tmp_path, target, index):
    environment = _publisher_job_environment(target)
    config = _additional_targets()
    environment.update(
        {
            "IBKR_ACCOUNT_FACTS_TARGET": target,
            "IBKR_ACCOUNT_FACTS_ADDITIONAL_TARGETS_JSON": json.dumps(config),
            "GITHUB_ENV": str(tmp_path / "github-env"),
            "IBKR_ACCOUNT_FACTS_REPORT_NAME": "20261001T125959Z.json",
        }
    )
    root = Path(__file__).parents[1]
    helper = subprocess.run(
        [sys.executable, "scripts/configure_account_facts_target.py"],
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert helper.returncode == 0, helper.stderr
    assert helper.stdout == f"::add-mask::private-project-{index}\n"
    exported = {}
    for line in Path(environment["GITHUB_ENV"]).read_text(encoding="utf-8").splitlines():
        key, value = line.split("=", 1)
        exported[key] = value
    assert set(exported) == {"GCP_PROJECT_ID", "IBKR_ACCOUNT_FACTS_PROJECT_ID"}
    assert exported["GCP_PROJECT_ID"] == exported["IBKR_ACCOUNT_FACTS_PROJECT_ID"]
    assert exported["IBKR_ACCOUNT_FACTS_PROJECT_ID"] == f"private-project-{index}"
    assert environment["IBKR_ACCOUNT_FACTS_TARGET_ID"] == "ibkr-example"
    assert environment["IBKR_ACCOUNT_FACTS_REPORT_PREFIX"] == "gs://example-private/ibkr/reports"
    assert environment["IBKR_ACCOUNT_FACTS_ACCOUNT_SELECTOR_JSON"] == '["U00000001"]'
    environment.update(exported)

    child = r'''
import contextlib, io, json, os
from datetime import datetime, timezone
import scripts.publish_account_facts_from_report as publisher

class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 10, 1, 13, 0, tzinfo=timezone.utc)
publisher.datetime = FrozenDateTime
selected_config = publisher.additional_target_environment(os.environ["IBKR_ACCOUNT_FACTS_TARGET"])
prefix = selected_config["IBKR_ACCOUNT_FACTS_REPORT_PREFIX"]
project = selected_config["IBKR_ACCOUNT_FACTS_PROJECT_ID"]
selector = json.loads(selected_config["IBKR_ACCOUNT_FACTS_ACCOUNT_SELECTOR_JSON"])
report_name = os.environ["IBKR_ACCOUNT_FACTS_REPORT_NAME"]
uri = f"{prefix.rstrip('/')}/2026-10/{report_name}"
report = {
    "schema_version": "runtime_report.v1",
    "platform": "interactive_brokers",
    "deploy_target": "cloud_run",
    "project_id": project,
    "service_name": selected_config["IBKR_ACCOUNT_FACTS_SERVICE_NAME"],
    "account_scope": selected_config["IBKR_ACCOUNT_FACTS_ACCOUNT_SCOPE"],
    "runtime_target": {
        "account_selector": selector,
        "deployment_selector": selected_config["IBKR_ACCOUNT_FACTS_DEPLOYMENT_SELECTOR"],
    },
    "diagnostics": {"runtime_revision": selected_config["IBKR_ACCOUNT_FACTS_RUNTIME_REVISION"]},
    "runtime_release_receipt": {"attestation_state": "legacy_unattested"},
    "started_at": "2026-10-01T12:59:00Z",
    "finished_at": "2026-10-01T13:00:00Z",
    "summary": {"account_facts": {
        "schema_version": "ibkr_account_snapshot.v1",
        "account_ids": selector,
        "currency": "USD",
        "observed_at": "2026-10-01T12:59:30Z",
        "net_assets": "123.45",
        "cash": [{"currency": "USD", "cash_balance": "12.34", "source_tag": "CashBalance"}],
    }},
}
calls = {"listing": 0, "reports": 0, "posts": 0}
def latest_report_uri(**_kwargs):
    calls["listing"] += 1
    raise AssertionError("exact report selection must not list latest reports")
def load_report(requested_uri, *, project_id):
    assert requested_uri == uri
    assert project_id == os.environ["IBKR_ACCOUNT_FACTS_PROJECT_ID"]
    calls["reports"] += 1
    return report
class Response:
    status = 200
    def __enter__(self): return self
    def __exit__(self, *_args): return False
    def read(self, _limit=-1): return b'{"ok":true,"stored":true,"unchanged":false}'
class Opener:
    def open(self, request, *, timeout):
        calls["posts"] += 1
        assert request.method == "POST" and timeout == 15
        return Response()
publisher._latest_report_uri = latest_report_uri
publisher._load_gcs_report = load_report
publisher.build_opener = lambda *_args: Opener()
captured = io.StringIO()
with contextlib.redirect_stdout(captured):
    returncode = publisher.main()
print(json.dumps({"returncode": returncode, "cli": captured.getvalue().strip(), "calls": calls}))
'''
    publisher_run = subprocess.run(
        [sys.executable, "-c", child],
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert publisher_run.returncode == 0, publisher_run.stderr
    assert publisher_run.stderr == ""
    result = json.loads(publisher_run.stdout)
    assert result == {
        "returncode": 0,
        "cli": "published:unknown",
        "calls": {
            "listing": 0,
            "reports": 1,
            "posts": 1,
        },
    }
    assert helper.stdout == f"::add-mask::private-project-{index}\n"
    assert f"private-project-{index}" not in publisher_run.stdout
    assert f"private-revision-{index}" not in helper.stdout + publisher_run.stdout


def test_workflow_explicit_report_name_skips_only_manual_heartbeat():
    workflow = Path(__file__).parents[1] / ".github/workflows/execution-report-heartbeat.yml"
    source = workflow.read_text()
    assert "account_facts_report_name:" in source
    assert 'type: string\n        default: ""' in source
    heartbeat_if = source.split("  heartbeat:", 1)[1].split("  account-facts-publisher:", 1)[0]
    assert "github.event_name != 'workflow_dispatch'" in heartbeat_if
    assert "inputs.account_facts_target != 'primary-live'" in heartbeat_if
    assert "inputs.account_facts_report_name == ''" in heartbeat_if
    for slot in ("additional-1", "additional-2", "additional-3"):
        assert f"inputs.account_facts_target != '{slot}'" in heartbeat_if
    publisher_job = source.split("  account-facts-publisher:", 1)[1].split("  paused-refresh-preflight:", 1)[0]
    assert "github.event_name == 'schedule'" in publisher_job
    assert "inputs.account_facts_target == 'additional-1'" in publisher_job
    assert "inputs.account_facts_target == 'additional-2'" in publisher_job
    assert "inputs.account_facts_target == 'additional-3'" in publisher_job
    assert "target: ${{ fromJSON(" in publisher_job
    assert publisher_job.index("Select protected additional target before cloud authentication") < publisher_job.index(
        "google-github-actions/auth@7c6bc770dae815cd3e89ee6cdf493a5fab2cc093"
    )
    assert publisher_job.index("google-github-actions/auth@7c6bc770dae815cd3e89ee6cdf493a5fab2cc093") < publisher_job.index(
        "Publish one validated report"
    )


def test_workflow_natural_additional_publication_has_independent_default_off_flags():
    workflow = Path(__file__).parents[1] / ".github/workflows/execution-report-heartbeat.yml"
    source = workflow.read_text()
    publisher_job = source.split("  account-facts-publisher:", 1)[1].split(
        "  paused-refresh-preflight:", 1
    )[0]
    assert "vars.IBKR_ACCOUNT_FACTS_ADDITIONAL_DAILY_ENABLED == 'true'" in publisher_job
    assert "Select protected additional target before cloud authentication" in publisher_job
    assert publisher_job.index("Select protected additional target before cloud authentication") < publisher_job.index(
        "google-github-actions/auth@7c6bc770dae815cd3e89ee6cdf493a5fab2cc093"
    )
    assert "target: ${{ fromJSON(" in publisher_job
    assert "[\"primary-live\"{0}{1}]" in publisher_job
    assert "vars.IBKR_ACCOUNT_FACTS_ADDITIONAL_DAILY_ENABLED == 'true' && ',\"additional-1\"' || ''" in publisher_job
    assert (
        "vars.IBKR_ACCOUNT_FACTS_REMAINING_DAILY_ENABLED == 'true' "
        "&& ',\"additional-2\",\"additional-3\"' || ''"
    ) in publisher_job
    assert "format('[\"{0}\"]', inputs.account_facts_target || 'primary-live')" in publisher_job
    assert _publisher_job_environment("additional-1")["IBKR_ACCOUNT_FACTS_TARGET"] == "additional-1"


@pytest.mark.parametrize(
    "event,first_flag,remaining_flag,target,expected",
    [
        ("schedule", None, None, None, ["primary-live"]),
        ("schedule", "false", "false", None, ["primary-live"]),
        ("schedule", "true", "false", None, ["primary-live", "additional-1"]),
        ("schedule", "false", "true", None, ["primary-live", "additional-2", "additional-3"]),
        ("schedule", "true", "true", None, ["primary-live", "additional-1", "additional-2", "additional-3"]),
        ("schedule", "True", "False", None, ["primary-live", "additional-1"]),
        ("schedule", "FALSE", "TRUE", None, ["primary-live", "additional-2", "additional-3"]),
        ("schedule", "TRUE", "TRUE", None, ["primary-live", "additional-1", "additional-2", "additional-3"]),
        ("schedule", "1", "yes", None, ["primary-live"]),
        ("workflow_dispatch", None, None, "additional-1", ["additional-1"]),
        ("workflow_dispatch", None, None, "additional-2", ["additional-2"]),
        ("workflow_dispatch", None, None, "additional-3", ["additional-3"]),
        ("workflow_dispatch", "true", "true", "additional-2", ["additional-2"]),
        ("workflow_dispatch", "true", "true", "disabled", []),
    ],
)
def test_publisher_target_selection_is_single_manual_or_independent_schedule_opt_in(
    event, first_flag, remaining_flag, target, expected
):
    if event == "schedule":
        # GitHub Actions string equality is case-insensitive.
        include_first = isinstance(first_flag, str) and first_flag.casefold() == "true"
        include_remaining = isinstance(remaining_flag, str) and remaining_flag.casefold() == "true"
        actual = ["primary-live"]
        if include_first:
            actual.append("additional-1")
        if include_remaining:
            actual.extend(("additional-2", "additional-3"))
    else:
        actual = [target] if target in {"primary-live", "additional-1", "additional-2", "additional-3"} else []
    assert actual == expected


def test_latest_report_listing_is_confined_to_exact_prefix(monkeypatch):
    seen = []

    class Result:
        returncode = 0
        stderr = ""

        def __init__(self, stdout):
            self.stdout = stdout

    def run(argv, **_kwargs):
        seen.append(argv[3])
        assert argv[:3] == ("gcloud", "storage", "ls")
        assert "--uri" not in argv
        return Result(
            "gs://bucket/root/interactive_brokers/example-profile/live-primary/2026-09/"
            "20260930T010000Z.json\n"
            "gs://bucket/root/interactive_brokers/example-profile/live-primary-other/2026-09/"
            "20260930T010500Z.json\n"
        )

    monkeypatch.setattr(publisher.subprocess, "run", run)
    uri = publisher._latest_report_uri(
        prefix="gs://bucket/root/interactive_brokers/example-profile/live-primary",
        project_id="project",
        now=datetime(2026, 9, 30, 1, 10, tzinfo=timezone.utc),
    )
    assert uri.endswith("/2026-09/20260930T010000Z.json")
    assert all("live-primary/" in value for value in seen)


def test_named_report_uri_uses_strict_utc_filename_and_protected_prefix():
    now = datetime(2026, 10, 1, 13, 0, tzinfo=timezone.utc)
    assert publisher._named_report_uri(
        prefix="gs://example-private/reports/ibkr",
        report_name="20261001T125959Z.json",
        now=now,
    ) == "gs://example-private/reports/ibkr/2026-10/20261001T125959Z.json"

    for report_name in (
        "20260230T120000Z.json",
        "2026101T125959Z.json",
        "20261001T130001Z.json",
        "gs://attacker.example/20261001T125959Z.json",
        "../20261001T125959Z.json",
        "20261001T125959Z.json/extra",
    ):
        with pytest.raises(publisher._ProjectionError):
            publisher._named_report_uri(
                prefix="gs://example-private/reports/ibkr",
                report_name=report_name,
                now=now,
            )


def test_named_report_cli_skips_listing_and_rejects_bad_or_future_names_before_post(
    monkeypatch, capsys
):
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 1, 13, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(publisher, "datetime", FrozenDateTime)
    for name, reason in (
        ("20260230T120000Z.json", "report_name_invalid"),
        ("20261001T130001Z.json", "report_name_future"),
        ("gs://attacker.example/report.json", "report_name_invalid"),
    ):
        monkeypatch.setenv("IBKR_ACCOUNT_FACTS_TARGET", publisher.IBKR_ACCOUNT_FACTS_PRIMARY_TARGET)
        monkeypatch.setenv("IBKR_ACCOUNT_FACTS_REPORT_PREFIX", "gs://example-private/reports/ibkr")
        monkeypatch.setenv("IBKR_ACCOUNT_FACTS_TARGET_ID", "ibkr-primary")
        monkeypatch.setenv("IBKR_ACCOUNT_FACTS_PROJECT_ID", "example-project")
        monkeypatch.setenv("IBKR_ACCOUNT_FACTS_SERVICE_NAME", "ibkr-primary-service")
        monkeypatch.setenv("IBKR_ACCOUNT_FACTS_RUNTIME_REVISION", "runtime-revision-001")
        monkeypatch.setenv("IBKR_ACCOUNT_FACTS_ACCOUNT_SCOPE", "live-primary")
        monkeypatch.setenv("IBKR_ACCOUNT_FACTS_ACCOUNT_SELECTOR_JSON", '["U00000001"]')
        monkeypatch.setenv("IBKR_ACCOUNT_FACTS_DEPLOYMENT_SELECTOR", "live-primary")
        monkeypatch.setenv("IBKR_ACCOUNT_FACTS_REPORT_NAME", name)
        monkeypatch.setattr(
            publisher,
            "_latest_report_uri",
            lambda **_kwargs: pytest.fail("explicit report selection must not list latest reports"),
        )
        monkeypatch.setattr(
            publisher,
            "_load_gcs_report",
            lambda *_args, **_kwargs: pytest.fail("invalid report name must stop before GCS read"),
        )
        monkeypatch.setattr(
            publisher,
            "publish_ibkr_account_facts_history",
            lambda *_args, **_kwargs: pytest.fail("invalid report name must stop before POST"),
        )

        assert publisher.main() == 1
        assert capsys.readouterr().out.strip() == f"skipped:{reason}"


def test_named_report_cli_loads_only_exact_prefix_derived_object(monkeypatch, capsys):
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_TARGET", publisher.IBKR_ACCOUNT_FACTS_PRIMARY_TARGET)
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_REPORT_PREFIX", "gs://example-private/reports/ibkr")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_TARGET_ID", "ibkr-primary")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_PROJECT_ID", "example-project")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_SERVICE_NAME", "ibkr-primary-service")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_RUNTIME_REVISION", "runtime-revision-001")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_ACCOUNT_SCOPE", "live-primary")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_ACCOUNT_SELECTOR_JSON", '["U00000001"]')
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_DEPLOYMENT_SELECTOR", "live-primary")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_REPORT_NAME", "20261001T125959Z.json")
    selected = []
    monkeypatch.setattr(
        publisher,
        "_latest_report_uri",
        lambda **_kwargs: pytest.fail("explicit report selection must not list latest reports"),
    )
    monkeypatch.setattr(
        publisher,
        "_load_gcs_report",
        lambda uri, **_kwargs: selected.append(uri) or _report(),
    )
    monkeypatch.setattr(
        publisher,
        "publish_ibkr_account_facts_history",
        lambda _report, **kwargs: {"status": "published"},
    )

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 1, 13, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(publisher, "datetime", FrozenDateTime)
    assert publisher.main() == 0
    assert selected == ["gs://example-private/reports/ibkr/2026-10/20261001T125959Z.json"]
    assert capsys.readouterr().out.strip() == "published:unknown"


def test_empty_named_report_preserves_latest_report_selection(monkeypatch, capsys):
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_TARGET", publisher.IBKR_ACCOUNT_FACTS_PRIMARY_TARGET)
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_REPORT_PREFIX", "gs://example-private/reports/ibkr")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_TARGET_ID", "ibkr-primary")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_PROJECT_ID", "example-project")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_SERVICE_NAME", "ibkr-primary-service")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_RUNTIME_REVISION", "runtime-revision-001")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_ACCOUNT_SCOPE", "live-primary")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_ACCOUNT_SELECTOR_JSON", '["U00000001"]')
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_DEPLOYMENT_SELECTOR", "live-primary")
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_REPORT_NAME", "")
    latest = []
    loaded = []
    monkeypatch.setattr(
        publisher,
        "_latest_report_uri",
        lambda **_kwargs: latest.append(True) or "gs://example-private/reports/ibkr/2026-10/20261001T120000Z.json",
    )
    monkeypatch.setattr(
        publisher,
        "_load_gcs_report",
        lambda uri, **_kwargs: loaded.append(uri) or _report(),
    )
    monkeypatch.setattr(
        publisher,
        "publish_ibkr_account_facts_history",
        lambda _report, **_kwargs: {"status": "published"},
    )
    assert publisher.main() == 0
    assert latest == [True]
    assert loaded == ["gs://example-private/reports/ibkr/2026-10/20261001T120000Z.json"]
    assert capsys.readouterr().out.strip() == "published:unknown"


_IDENTITY_DIAGNOSTIC_CASES = [
    (("project_id",), "project_id"),
    (("service_name",), "service_name"),
    (("diagnostics", "runtime_revision"), "runtime_revision"),
    (("account_scope",), "account_scope"),
    (("runtime_target", "deployment_selector"), "deployment_selector"),
    (("runtime_target", "account_selector"), "account_selector"),
    (("runtime_release_receipt", "runtime_revision"), "runtime_release_receipt.runtime_revision"),
]


def _mutate_identity_field(report, path, value):
    container = report
    for key in path[:-1]:
        container = container[key]
    container[path[-1]] = value


@pytest.mark.parametrize("path,field", _IDENTITY_DIAGNOSTIC_CASES)
def test_identity_mismatch_reports_only_fixed_field_name(path, field):
    report = _report()
    marker = "PRIVATE_ACTUAL_IDENTITY_MARKER"
    value = [marker] if field == "account_selector" else marker
    _mutate_identity_field(report, path, value)

    result = _project(report)

    assert result == {
        "status": "skipped", "reason": "runtime_target_mismatch", "mismatched_fields": [field]
    }
    assert marker not in json.dumps(result)


@pytest.mark.parametrize("path,field", _IDENTITY_DIAGNOSTIC_CASES[:-1])
@pytest.mark.parametrize("value", [None, {}, ["PRIVATE_TYPE_MARKER"], True, " PRIVATE_TYPE_MARKER"])
def test_identity_mismatch_abnormal_values_keep_original_rejection(path, field, value):
    report = _report()
    _mutate_identity_field(report, path, value)

    result = _project(report)

    assert result == {
        "status": "skipped", "reason": "runtime_target_mismatch", "mismatched_fields": [field]
    }
    assert "PRIVATE_TYPE_MARKER" not in json.dumps(result)


def test_identity_diagnostic_stops_at_original_first_failed_check_group():
    report = _report()
    for path, field in _IDENTITY_DIAGNOSTIC_CASES:
        value = ["PRIVATE_MULTI_MARKER"] if field == "account_selector" else "PRIVATE_MULTI_MARKER"
        _mutate_identity_field(report, path, value)
    report["summary"] = "PRIVATE_LATER_SUMMARY_MARKER"

    result = _project(report)

    assert result == {
        "status": "skipped", "reason": "runtime_target_mismatch",
        "mismatched_fields": [field for _, field in _IDENTITY_DIAGNOSTIC_CASES[:-1]],
    }
    assert "PRIVATE" not in json.dumps(result)


def test_identity_diagnostic_does_not_read_receipt_after_earlier_mismatch():
    class UnreadableReceipt(dict):
        def get(self, *_args):
            pytest.fail("receipt comparison must remain after first identity rejection")

    report = _report()
    report["project_id"] = "PRIVATE_FIRST_GROUP_MARKER"
    report["runtime_release_receipt"] = UnreadableReceipt()
    assert _project(report) == {
        "status": "skipped", "reason": "runtime_target_mismatch",
        "mismatched_fields": ["project_id"],
    }


@pytest.mark.parametrize("field,value", [("runtime_target", None), ("diagnostics", []), ("runtime_release_receipt", "PRIVATE_STRUCTURE_MARKER")])
def test_unvalidated_report_keeps_original_reason_without_identity_metadata(field, value):
    report = _report()
    report[field] = value
    report["project_id"] = "PRIVATE_PROJECT_MARKER"
    assert _project(report) == {"status": "skipped", "reason": "runtime_report_invalid"}


@pytest.mark.parametrize(
    "fields,expected",
    [
        (None, []),
        ({"project_id": "PRIVATE_VALUE_MARKER"}, []),
        ("project_id PRIVATE_FIELD_MARKER", []),
        (["account_selector", "PRIVATE_FIELD_MARKER", {}, "project_id", "project_id"], ["project_id", "account_selector"]),
        ([None, True, 3], []),
    ],
)
def test_cli_identity_diagnostic_filters_untrusted_metadata(fields, expected):
    result = {
        "status": "skipped", "reason": "runtime_target_mismatch", "mismatched_fields": fields,
        "expected": "PRIVATE_EXPECTED_MARKER", "actual": "PRIVATE_ACTUAL_MARKER",
        "source_report_uri": "gs://private-uri-marker/path",
    }
    output = publisher._format_identity_mismatch_diagnostic(result)
    assert json.loads(output) == {
        "reason": "runtime_target_mismatch", "mismatched_fields": expected
    }
    assert "PRIVATE" not in output and "private-uri-marker" not in output


@pytest.mark.parametrize("status,reason", [("published", "runtime_target_mismatch"), ("skipped", "PRIVATE_REASON_MARKER")])
def test_cli_identity_diagnostic_does_not_emit_for_other_outcomes(status, reason):
    assert publisher._format_identity_mismatch_diagnostic({
        "status": status, "reason": reason, "mismatched_fields": ["project_id"]
    }) is None


def test_cli_identity_mismatch_keeps_first_line_exit_and_hides_private_values(monkeypatch, capsys):
    now = datetime(2026, 9, 30, 1, 1, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    environment = {
        "IBKR_ACCOUNT_FACTS_TARGET": "primary-live",
        "IBKR_ACCOUNT_FACTS_REPORT_PREFIX": "gs://private-prefix-marker/reports",
        "IBKR_ACCOUNT_FACTS_TARGET_ID": "private-target-marker",
        "IBKR_ACCOUNT_FACTS_PROJECT_ID": "PRIVATE_EXPECTED_PROJECT_MARKER",
        "IBKR_ACCOUNT_FACTS_SERVICE_NAME": "PRIVATE_EXPECTED_SERVICE_MARKER",
        "IBKR_ACCOUNT_FACTS_RUNTIME_REVISION": "PRIVATE_EXPECTED_REVISION_MARKER",
        "IBKR_ACCOUNT_FACTS_ACCOUNT_SCOPE": "PRIVATE_EXPECTED_SCOPE_MARKER",
        "IBKR_ACCOUNT_FACTS_ACCOUNT_SELECTOR_JSON": '["U00000999"]',
        "IBKR_ACCOUNT_FACTS_DEPLOYMENT_SELECTOR": "PRIVATE_EXPECTED_DEPLOYMENT_MARKER",
        "IBKR_ACCOUNT_FACTS_SYNC_URL": publisher.IBKR_ACCOUNT_FACTS_SYNC_URL,
        "IBKR_ACCOUNT_FACTS_SYNC_TOKEN": "PRIVATE_TOKEN_MARKER",
    }
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("IBKR_ACCOUNT_FACTS_REPORT_NAME", raising=False)
    monkeypatch.setattr(publisher, "datetime", FrozenDateTime)
    monkeypatch.setattr(publisher, "_latest_report_uri", lambda **_kwargs: "gs://private-prefix-marker/reports/2026-09/20260930T010000Z.json")
    monkeypatch.setattr(publisher, "_load_gcs_report", lambda *_args, **_kwargs: _report())
    monkeypatch.setattr(publisher, "build_opener", lambda *_args: pytest.fail("mismatch must stop before POST"))

    assert publisher.main() == 1
    output = capsys.readouterr().out
    lines = output.splitlines()
    assert lines[0] == "skipped:runtime_target_mismatch"
    assert len(lines) == 2
    assert json.loads(lines[1]) == {
        "reason": "runtime_target_mismatch",
        "mismatched_fields": [field for _, field in _IDENTITY_DIAGNOSTIC_CASES[:-1]],
    }
    for marker in ["PRIVATE", "private-prefix-marker", "private-target-marker", "U00000001", "U00000999", "ibkr-primary-service"]:
        assert marker not in output


def test_complete_empty_inventory_survives_projection_and_explicit_opt_in():
    report = _report()
    facts = report["summary"]["account_facts"]
    facts.update(broker_reported_positions=[], broker_reported_positions_scope="stocks_only",
                 broker_reported_positions_complete=True)
    projected = _project(report)
    assert projected["broker_reported_positions"] == []
    assert projected["broker_reported_positions_complete"] is True
    assert publisher.prepare_sync_payload(projected, include_positions=True)["broker_reported_positions_complete"] is True
    assert not any(k.startswith("broker_reported_positions") for k in publisher.prepare_sync_payload(projected))
    for flag in (None, False, "true"):
        facts["broker_reported_positions_complete"] = flag
        assert "broker_reported_positions" not in _project(report)


def test_stable_binding_rejects_invalid_cloud_run_revision_and_bad_receipt():
    for bad_rev in ("ibkr-primary-service-abc-", "ibkr-primary-service-" + "a" * 50):
        report = _report()
        report["diagnostics"]["runtime_revision"] = bad_rev
        report["runtime_release_receipt"]["runtime_revision"] = bad_rev
        result = project_ibkr_account_facts_history(
            report,
            target_id="ibkr-primary",
            expected_report_prefix="gs://example-reports/ibkr",
            source_report_uri="gs://example-reports/ibkr/report-1.json",
            expected_project_id="example-project",
            expected_service_name="ibkr-primary-service",
            expected_runtime_revision="",
            expected_account_scope="live-primary",
            expected_account_selector=["U00000001"],
            expected_deployment_selector="live-primary",
            stable_binding=True,
            allow_unpinned_revision=True,
        )
        assert result["status"] == "skipped"
        assert result["reason"] == "runtime_target_mismatch"
        assert "runtime_revision" in result["mismatched_fields"]

    # Without allow_unpinned_revision=True, even direct projection calls fail closed on empty revision.
    direct_unpinned_denied = project_ibkr_account_facts_history(
        _report(),
        target_id="ibkr-primary",
        expected_report_prefix="gs://example-reports/ibkr",
        source_report_uri="gs://example-reports/ibkr/report-1.json",
        expected_project_id="example-project",
        expected_service_name="ibkr-primary-service",
        expected_runtime_revision="",
        expected_account_scope="live-primary",
        expected_account_selector=["U00000001"],
        expected_deployment_selector="live-primary",
        stable_binding=True,
    )
    assert direct_unpinned_denied == {"status": "skipped", "reason": "expected_target_invalid"}

    for bad_receipt_rev in ("", 123, " ibkr-primary-service-00002-new"):
        report = _report()
        report["diagnostics"]["runtime_revision"] = "ibkr-primary-service-00002-new"
        report["runtime_release_receipt"]["runtime_revision"] = bad_receipt_rev
        result = project_ibkr_account_facts_history(
            report,
            target_id="ibkr-primary",
            expected_report_prefix="gs://example-reports/ibkr",
            source_report_uri="gs://example-reports/ibkr/report-1.json",
            expected_project_id="example-project",
            expected_service_name="ibkr-primary-service",
            expected_runtime_revision="",
            expected_account_scope="live-primary",
            expected_account_selector=["U00000001"],
            expected_deployment_selector="live-primary",
            stable_binding=True,
            allow_unpinned_revision=True,
        )
        assert result["status"] == "skipped"
        assert result["reason"] == "runtime_target_mismatch"
        assert result["mismatched_fields"] == ["runtime_release_receipt.runtime_revision"]


def test_stable_binding_resolve_serving_fails_closed_on_empty_lookup(monkeypatch, capsys):
    env = {
        "IBKR_ACCOUNT_FACTS_TARGET": publisher.IBKR_ACCOUNT_FACTS_PRIMARY_TARGET,
        "IBKR_ACCOUNT_FACTS_TARGET_ID": "ibkr-primary",
        "IBKR_ACCOUNT_FACTS_REPORT_PREFIX": "gs://example-reports/ibkr",
        "IBKR_ACCOUNT_FACTS_PROJECT_ID": "example-project",
        "IBKR_ACCOUNT_FACTS_SERVICE_NAME": "ibkr-primary-service",
        "IBKR_ACCOUNT_FACTS_ACCOUNT_SCOPE": "live-primary",
        "IBKR_ACCOUNT_FACTS_ACCOUNT_SELECTOR_JSON": '["U00000001"]',
        "IBKR_ACCOUNT_FACTS_DEPLOYMENT_SELECTOR": "live-primary",
        "IBKR_ACCOUNT_FACTS_STABLE_BINDING": "true",
        "IBKR_ACCOUNT_FACTS_RESOLVE_SERVING_REVISION": "true",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("IBKR_ACCOUNT_FACTS_RUNTIME_REVISION", raising=False)
    monkeypatch.delenv("IBKR_ACCOUNT_FACTS_REPORT_NAME", raising=False)
    monkeypatch.setattr(publisher, "_serving_runtime_revision", lambda _expected: "")
    assert publisher.main() == 1
    assert capsys.readouterr().out.splitlines()[0] == "skipped:serving_revision_unavailable"


def test_stable_binding_selector_skips_market_closed_report_with_empty_expected_revision(monkeypatch):
    latest_uri = "gs://example-bucket/ibkr/reports/2026-09/20260930T010000Z.json"
    older_uri = "gs://example-bucket/ibkr/reports/2026-09/20260929T010000Z.json"
    closed_report = _report()
    closed_report["status"] = "skipped"
    closed_report["diagnostics"]["skip_reason"] = "market_closed"
    closed_report["diagnostics"]["runtime_revision"] = "ibkr-primary-service-00002-new"
    closed_report["runtime_release_receipt"]["runtime_revision"] = "ibkr-primary-service-00002-new"
    closed_report.pop("summary", None)
    snapshot_report = _report()
    snapshot_report["diagnostics"]["runtime_revision"] = "ibkr-primary-service-00002-new"
    snapshot_report["runtime_release_receipt"]["runtime_revision"] = "ibkr-primary-service-00002-new"

    monkeypatch.setattr(publisher, "_latest_report_uri", lambda **_kwargs: latest_uri)
    monkeypatch.setattr(publisher, "_report_candidate_uris", lambda **_kwargs: [latest_uri, older_uri])
    monkeypatch.setattr(
        publisher,
        "_load_gcs_report",
        lambda uri, **_kwargs: closed_report if uri == latest_uri else snapshot_report,
    )
    expected = {
        "expected_report_prefix": "gs://example-bucket/ibkr/reports",
        "expected_project_id": "example-project",
        "expected_service_name": "ibkr-primary-service",
        "expected_runtime_revision": "",
        "expected_account_scope": "live-primary",
        "expected_account_selector": ("U00000001",),
        "expected_deployment_selector": "live-primary",
        "target_id": "ibkr-primary",
    }
    activity: dict = {}
    selected_uri, selected = publisher.select_account_facts_report(
        expected=expected,
        now=datetime(2026, 9, 30, 1, 5, tzinfo=timezone.utc),
        activity=activity,
        stable_binding=True,
        allow_unpinned_revision=True,
    )
    assert selected_uri == older_uri
    assert selected is snapshot_report
    assert activity["skipped_market_closed_reports"] == 1


def test_stable_binding_main_unpinned_publishes_rolled_revision_end_to_end(monkeypatch, capsys):
    assert publisher._text(None) == ""
    now = datetime(2026, 9, 30, 1, 5, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    rolled_report = _report()
    rolled_report["diagnostics"]["runtime_revision"] = "ibkr-primary-service-00009-r99"
    rolled_report["runtime_release_receipt"]["runtime_revision"] = "ibkr-primary-service-00009-r99"

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _limit=-1):
            return b'{"ok":true,"stored":true,"unchanged":false}'

    posted = []

    class Opener:
        def open(self, request, *, timeout):
            posted.append((request.method, timeout, json.loads(request.data.decode("utf-8"))))
            return Response()

    for unset_val in (None, ""):
        posted.clear()
        env = {
            "IBKR_ACCOUNT_FACTS_TARGET": publisher.IBKR_ACCOUNT_FACTS_PRIMARY_TARGET,
            "IBKR_ACCOUNT_FACTS_TARGET_ID": "ibkr-primary",
            "IBKR_ACCOUNT_FACTS_REPORT_PREFIX": "gs://example-reports/ibkr",
            "IBKR_ACCOUNT_FACTS_PROJECT_ID": "example-project",
            "IBKR_ACCOUNT_FACTS_SERVICE_NAME": "ibkr-primary-service",
            "IBKR_ACCOUNT_FACTS_ACCOUNT_SCOPE": "live-primary",
            "IBKR_ACCOUNT_FACTS_ACCOUNT_SELECTOR_JSON": '["U00000001"]',
            "IBKR_ACCOUNT_FACTS_DEPLOYMENT_SELECTOR": "live-primary",
            "IBKR_ACCOUNT_FACTS_STABLE_BINDING": "true",
            "IBKR_ACCOUNT_FACTS_SYNC_URL": publisher.IBKR_ACCOUNT_FACTS_SYNC_URL,
            "IBKR_ACCOUNT_FACTS_SYNC_TOKEN": "synthetic-sync-token",
        }
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        monkeypatch.delenv("IBKR_ACCOUNT_FACTS_RESOLVE_SERVING_REVISION", raising=False)
        monkeypatch.delenv("IBKR_ACCOUNT_FACTS_REPORT_NAME", raising=False)
        monkeypatch.delenv("IBKR_ACCOUNT_FACTS_ALLOW_UNPINNED_REVISION", raising=False)
        if unset_val is None:
            monkeypatch.delenv("IBKR_ACCOUNT_FACTS_RUNTIME_REVISION", raising=False)
        else:
            monkeypatch.setenv("IBKR_ACCOUNT_FACTS_RUNTIME_REVISION", unset_val)
        monkeypatch.setattr(publisher, "datetime", FrozenDateTime)
        monkeypatch.setattr(
            publisher,
            "_latest_report_uri",
            lambda **_kwargs: "gs://example-reports/ibkr/2026-09/20260930T010000Z.json",
        )
        monkeypatch.setattr(publisher, "_load_gcs_report", lambda *_args, **_kwargs: rolled_report)
        monkeypatch.setattr(publisher, "build_opener", lambda *_args: Opener())

        # Legacy mode (stable_binding off) keeps IBKR_ACCOUNT_FACTS_RUNTIME_REVISION required even with resolve_serving=true.
        monkeypatch.setenv("IBKR_ACCOUNT_FACTS_STABLE_BINDING", "false")
        monkeypatch.setenv("IBKR_ACCOUNT_FACTS_RESOLVE_SERVING_REVISION", "true")
        monkeypatch.delenv("IBKR_ACCOUNT_FACTS_ALLOW_UNPINNED_REVISION", raising=False)
        assert publisher.main() == 1
        assert capsys.readouterr().out.strip() == "skipped:target_config_unavailable"
        assert posted == []
        monkeypatch.setenv("IBKR_ACCOUNT_FACTS_STABLE_BINDING", "true")
        monkeypatch.delenv("IBKR_ACCOUNT_FACTS_RESOLVE_SERVING_REVISION", raising=False)

        # Without explicit IBKR_ACCOUNT_FACTS_ALLOW_UNPINNED_REVISION=true, unset revision still fails closed.
        assert publisher.main() == 1
        assert capsys.readouterr().out.strip() == "skipped:target_config_unavailable"
        assert posted == []

        # With explicit opt-in, main() accepts the rolled same-service revision and publishes.
        monkeypatch.setenv("IBKR_ACCOUNT_FACTS_ALLOW_UNPINNED_REVISION", "true")
        assert publisher.main() == 0
        assert capsys.readouterr().out.strip() == "published:unknown"
        assert len(posted) == 1
        assert posted[0][2]["source_binding"]["id"] == publisher._stable_bound_source_id(
            project_id="example-project",
            service_name="ibkr-primary-service",
            account_scope="live-primary",
            account_selector=("U00000001",),
            deployment_selector="live-primary",
        )


def test_stable_binding_resolve_serving_positive_end_to_end_pins_and_publishes(monkeypatch, capsys):
    now = datetime(2026, 9, 30, 1, 5, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    serving_rev = "ibkr-primary-service-00012-srv"
    report = _report()
    report["diagnostics"]["runtime_revision"] = serving_rev
    report["runtime_release_receipt"]["runtime_revision"] = serving_rev

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _limit=-1):
            return b'{"ok":true,"stored":true,"unchanged":false}'

    posted = []

    class Opener:
        def open(self, request, *, timeout):
            posted.append(json.loads(request.data.decode("utf-8")))
            return Response()

    for k, v in {
        "IBKR_ACCOUNT_FACTS_TARGET": publisher.IBKR_ACCOUNT_FACTS_PRIMARY_TARGET,
        "IBKR_ACCOUNT_FACTS_TARGET_ID": "ibkr-primary",
        "IBKR_ACCOUNT_FACTS_REPORT_PREFIX": "gs://example-reports/ibkr",
        "IBKR_ACCOUNT_FACTS_PROJECT_ID": "example-project",
        "IBKR_ACCOUNT_FACTS_SERVICE_NAME": "ibkr-primary-service",
        "IBKR_ACCOUNT_FACTS_ACCOUNT_SCOPE": "live-primary",
        "IBKR_ACCOUNT_FACTS_ACCOUNT_SELECTOR_JSON": '["U00000001"]',
        "IBKR_ACCOUNT_FACTS_DEPLOYMENT_SELECTOR": "live-primary",
        "IBKR_ACCOUNT_FACTS_STABLE_BINDING": "true",
        "IBKR_ACCOUNT_FACTS_RESOLVE_SERVING_REVISION": "true",
        "IBKR_ACCOUNT_FACTS_SYNC_URL": publisher.IBKR_ACCOUNT_FACTS_SYNC_URL,
        "IBKR_ACCOUNT_FACTS_SYNC_TOKEN": "synthetic-sync-token",
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("IBKR_ACCOUNT_FACTS_RUNTIME_REVISION", raising=False)
    monkeypatch.delenv("IBKR_ACCOUNT_FACTS_ALLOW_UNPINNED_REVISION", raising=False)
    monkeypatch.delenv("IBKR_ACCOUNT_FACTS_REPORT_NAME", raising=False)
    monkeypatch.setattr(publisher, "datetime", FrozenDateTime)
    monkeypatch.setattr(publisher, "_serving_runtime_revision", lambda _expected: serving_rev)
    monkeypatch.setattr(
        publisher,
        "_latest_report_uri",
        lambda **_kwargs: "gs://example-reports/ibkr/2026-09/20260930T010000Z.json",
    )
    monkeypatch.setattr(publisher, "_load_gcs_report", lambda *_args, **_kwargs: report)
    monkeypatch.setattr(publisher, "build_opener", lambda *_args: Opener())

    assert publisher.main() == 0
    assert capsys.readouterr().out.strip() == "published:unknown"
    assert len(posted) == 1

    # ALLOW_UNPINNED_REVISION=true without STABLE_BINDING=true still fails closed.
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_STABLE_BINDING", "false")
    monkeypatch.delenv("IBKR_ACCOUNT_FACTS_RESOLVE_SERVING_REVISION", raising=False)
    monkeypatch.setenv("IBKR_ACCOUNT_FACTS_ALLOW_UNPINNED_REVISION", "true")
    assert publisher.main() == 1
    assert capsys.readouterr().out.strip() == "skipped:target_config_unavailable"
