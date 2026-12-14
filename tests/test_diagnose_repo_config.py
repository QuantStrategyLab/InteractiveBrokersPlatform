"""Unit tests for scripts/diagnose_repo_config.py redaction and summaries."""
from __future__ import annotations

import json

from scripts.diagnose_repo_config import build_report


def test_build_report_redacts_service_names_urls_and_account_ids() -> None:
    acct_id = "U" + "000001"
    service = "ibkr-live-" + acct_id + "-svc"
    raw_url = "https://internal.example.test/api/evidence?code=sample"
    targets = {
        "targets": [
            {
                "service_name": service,
                "region": "us-central1",
                "include_reconciliation": True,
                "runtime_target": json.dumps({
                    "execution_mode": "live",
                    "strategy_profile": "live_" + acct_id,
                }),
            },
            {
                "service_name": "ibkr-paper-svc",
                "include_reconciliation": False,
                "runtime_target": {
                    "execution_mode": "paper",
                    "strategy_profile": "policy_v0_paper",
                },
            },
        ],
    }
    report = build_report({
        "CASH_ONLY_EXECUTION": "true",
        "CLOUD_RUN_REGION": "us-central1",
        "ENABLE_GITHUB_CLOUD_RUN_DEPLOY": "true",
        "EXECUTION_EVIDENCE_SYNC_URL": raw_url,
        "CLOUD_RUN_SERVICE_TARGETS_JSON": json.dumps(targets),
    })
    serialized = json.dumps(report)
    assert acct_id not in serialized
    assert service not in serialized
    assert "internal.example.test" not in serialized
    assert report["flags"]["CASH_ONLY_EXECUTION"] == {"configured": True, "value": "true"}
    assert report["flags"]["CLOUD_RUN_REGION"] == {"configured": True, "value": "us-central1"}
    assert report["flags"]["ENABLE_GITHUB_ENV_SYNC"] == {"configured": False, "value": None}
    assert report["execution_evidence_sync_url"] == {
        "configured": True,
        "valid_https_url": True,
        "has_path": True,
    }
    assert report["cloud_run_service_targets"]["target_count"] == 2
    assert report["cloud_run_service_targets"]["targets"][0] == {
        "valid": True,
        "execution_mode": "live",
        "strategy_profile": "live_[redacted]",
        "include_reconciliation": True,
        "has_service_name": True,
        "has_region": True,
    }
    assert report["cloud_run_service_targets"]["targets"][1] == {
        "valid": True,
        "execution_mode": "paper",
        "strategy_profile": "policy_v0_paper",
        "include_reconciliation": False,
        "has_service_name": True,
        "has_region": False,
    }


def test_build_report_handles_empty_and_malformed_inputs() -> None:
    report = build_report({
        "CLOUD_RUN_REGION": "not a valid value with spaces",
        "EXECUTION_EVIDENCE_SYNC_URL": "http://insecure.example.test",
        "CLOUD_RUN_SERVICE_TARGETS_JSON": "{bad-json",
    })
    assert report["flags"]["CLOUD_RUN_REGION"] == {"configured": True, "value": "[redacted]"}
    assert report["execution_evidence_sync_url"] == {
        "configured": True,
        "valid_https_url": False,
        "has_path": False,
    }
    assert report["cloud_run_service_targets"] == {
        "configured": True,
        "valid_json": False,
        "target_count": 0,
        "targets": [],
    }


def test_malformed_url_with_fullwidth_slash_does_not_raise_or_leak() -> None:
    report = build_report({
        "EXECUTION_EVIDENCE_SYNC_URL": "https://internal.example.test\uff0fapi/evidence",
    })
    serialized = json.dumps(report)
    assert "internal.example.test" not in serialized
    assert report["execution_evidence_sync_url"] == {
        "configured": True,
        "valid_https_url": False,
        "has_path": False,
    }
