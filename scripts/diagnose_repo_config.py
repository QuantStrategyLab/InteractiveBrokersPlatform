#!/usr/bin/env python3
"""Emit a redacted summary of repository-level IBKR configuration variables.

Safe for public GitHub Actions logs: outputs only validated scalar flags/region,
URL shape checks, and redacted target summaries (never service names, URLs,
project IDs, account IDs, or secrets).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from typing import Any
from urllib.parse import urlparse

SCALAR_VARS = (
    "CASH_ONLY_EXECUTION",
    "CLOUD_RUN_CLEANUP_ENABLED",
    "CLOUD_RUN_ENV_SYNC_WAIT_FOR_COMMIT",
    "CLOUD_RUN_REGION",
    "ENABLE_GITHUB_CLOUD_RUN_DEPLOY",
    "ENABLE_GITHUB_ENV_SYNC",
    "ENABLE_MAIN_PUSH_CLOUD_RUN_AUTOMATION",
    "IBKR_ACCOUNT_FACTS_ADDITIONAL_DAILY_ENABLED",
)
SAFE_SCALAR_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,64}$")
ACCOUNT_ID_RE = re.compile(r"(?<![A-Za-z0-9])(?:D?U\d{5,})(?![A-Za-z0-9])", re.IGNORECASE)


def _redact_profile(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    if len(text) > 64 or not SAFE_SCALAR_RE.fullmatch(text):
        return "[redacted]"
    return ACCOUNT_ID_RE.sub("[redacted]", text)


def summarize_scalar_flag(raw: Any) -> dict[str, Any]:
    text = str(raw or "").strip()
    if not text:
        return {"configured": False, "value": None}
    safe = ACCOUNT_ID_RE.sub("[redacted]", text) if SAFE_SCALAR_RE.fullmatch(text) else "[redacted]"
    return {"configured": True, "value": safe}


def summarize_url(raw: Any) -> dict[str, bool]:
    text = str(raw or "").strip()
    if not text:
        return {"configured": False, "valid_https_url": False, "has_path": False}
    try:
        parsed = urlparse(text)
    except ValueError:
        return {"configured": True, "valid_https_url": False, "has_path": False}
    valid_https = parsed.scheme == "https" and bool(parsed.netloc)
    has_path = bool(parsed.path and parsed.path != "/")
    return {"configured": True, "valid_https_url": valid_https, "has_path": has_path}


def _extract_runtime_dict(item: dict[str, Any]) -> dict[str, Any]:
    runtime = item.get("runtime_target")
    if isinstance(runtime, str):
        try:
            runtime = json.loads(runtime)
        except ValueError:
            return {}
    return runtime if isinstance(runtime, dict) else {}


def _summarize_target_entry(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        return {"valid": False}
    runtime = _extract_runtime_dict(item)
    mode = _redact_profile(runtime.get("execution_mode") or item.get("execution_mode"))
    profile = _redact_profile(runtime.get("strategy_profile") or item.get("profile"))
    return {
        "valid": True,
        "execution_mode": mode,
        "strategy_profile": profile,
        "include_reconciliation": bool(item.get("include_reconciliation") is True),
        "has_service_name": bool(str(item.get("service_name") or item.get("service") or "").strip()),
        "has_region": bool(str(item.get("region") or "").strip()),
    }


def summarize_targets_json(raw: Any) -> dict[str, Any]:
    text = str(raw or "").strip()
    if not text:
        return {"configured": False, "valid_json": False, "target_count": 0, "targets": []}
    try:
        payload = json.loads(text)
    except ValueError:
        return {"configured": True, "valid_json": False, "target_count": 0, "targets": []}
    entries = payload.get("targets") if isinstance(payload, dict) else payload
    if not isinstance(entries, list):
        return {"configured": True, "valid_json": False, "target_count": 0, "targets": []}
    summarized = [_summarize_target_entry(item) for item in entries]
    return {
        "configured": True,
        "valid_json": True,
        "target_count": len(summarized),
        "targets": summarized,
    }


def build_report(env: dict[str, str] | None = None) -> dict[str, Any]:
    source = os.environ if env is None else env
    return {
        "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "flags": {name: summarize_scalar_flag(source.get(name, "")) for name in SCALAR_VARS},
        "execution_evidence_sync_url": summarize_url(source.get("EXECUTION_EVIDENCE_SYNC_URL", "")),
        "cloud_run_service_targets": summarize_targets_json(
            source.get("CLOUD_RUN_SERVICE_TARGETS_JSON", ""),
        ),
    }


def main() -> int:
    report = build_report()
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
