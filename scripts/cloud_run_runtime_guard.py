#!/usr/bin/env python3
"""Interactive Brokers wrapper for the shared Cloud Run runtime guard.

The orchestration, profile defaults and pure checks live in
``quant_platform_kit.cloud``.  This module keeps IBKR's historical helper
names, Telegram wording and monkeypatch seams so existing callers and tests
continue to behave exactly as before.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from types import SimpleNamespace
from typing import Any

from quant_platform_kit.cloud import _runtime_guard_checks as checks
from quant_platform_kit.cloud import cloud_run_runtime_guard as shared
from quant_platform_kit.cloud.cloud_run_runtime_guard import (
    GuardConfigurationError,
    GuardOptions,
    RuntimeGuardProfile,
    run_runtime_guard,
)
from quant_platform_kit.common.operational_notification_localization import (
    format_operational_alert as format_operational_alert,
    operational_notification_text as operational_notification_text,
    resolve_operational_notification_locale as resolve_operational_notification_locale,
)

try:
    from scripts import runtime_guard_alert_dedupe as alert_dedupe
except ModuleNotFoundError:  # executed as `python scripts/cloud_run_runtime_guard.py`
    import runtime_guard_alert_dedupe as alert_dedupe  # type: ignore[no-redef]


ERROR_SEVERITIES = set(checks.ERROR_SEVERITIES)
FAILURE_WORDS = checks.FAILURE_WORDS
SCHEDULER_CLOUD_RUN_DEDUP_SECONDS = checks.SCHEDULER_CLOUD_RUN_DEDUP_SECONDS
DEFAULT_LOG_QUERY_MAX_ATTEMPTS = checks.DEFAULT_LOG_QUERY_MAX_ATTEMPTS
DEFAULT_LOG_QUERY_RETRY_SECONDS = checks.DEFAULT_LOG_QUERY_RETRY_SECONDS
_RETRYABLE_LOG_QUERY_MARKERS = checks.RETRYABLE_LOG_QUERY_MARKERS

PROFILE = RuntimeGuardProfile(
    alert_name="InteractiveBrokersPlatform",
    localize_alert_issues=True,
    include_project_in_alert_context=False,
    alert_name_from_env=False,
    scheduler_regex_error_fails_run=True,
    disable_link_preview=True,
    verbose_gcloud_errors=False,
    success_line_style="count",
)

_split_values = checks.split_values
_cloud_run_log_filter = checks.cloud_run_log_filter
_scheduler_job_names = checks.scheduler_job_names
_job_matches_service = checks.job_matches_service
_entry_job_name = checks.entry_job_name
_scheduler_entry_since = checks.scheduler_entry_since
_is_duplicate_scheduler_failure = checks.is_duplicate_scheduler_failure
_parse_timestamp = checks.parse_timestamp
_format_timestamp = checks.format_timestamp
_is_retryable_log_query_error = checks.is_retryable_log_query_error
_status = checks.entry_status
_entry_text = checks.entry_text
_request_path = checks.request_path
_is_success = checks.is_success
_target_field = checks.target_field
_runtime_target = checks.runtime_target
_coerce_bool = checks.coerce_bool
_target_enabled = checks.target_enabled
_target_service_names = checks.target_service_names


def _env_bool(name: str, default: bool = False) -> bool:
    return checks.env_bool(os.environ, name, default)


def _notification_locale() -> str:
    return checks.notification_locale(os.environ)


def _notice(key: str, /, **values: object) -> str:
    return checks.notice(os.environ, key, **values)


def _display_service() -> str:
    return checks.display_service(os.environ)


def _display_failure_count(count: int, source: str) -> str:
    return checks.display_failure_count(os.environ, count, source)


def _load_services() -> list[str]:
    return checks.load_services(os.environ, PROFILE)


def _service_job_aliases(service: str) -> list[str]:
    name = str(service or "").strip()
    aliases = [name, name.removesuffix("-service")] if name.endswith("-service") else [name]
    return list(dict.fromkeys(aliases)) if name else []


def _scheduler_job_pattern_for_services(services: list[str]) -> str:
    return checks.scheduler_job_pattern_for_services(services)


def _services_without_success(
    services: list[str],
    success_count_by_service: dict[str, int],
    queried_services: set[str],
) -> list[str]:
    return [s for s in services if s in queried_services and success_count_by_service.get(s, 0) == 0]


def _run_gcloud(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, text=True, capture_output=True, check=False)


def _run_gcloud_json(args: Sequence[str], context: str) -> Any:
    return shared._run_gcloud_json(args, context, _run_gcloud)


def _log_query_retry_config() -> tuple[int, float]:
    return checks.log_query_retry_config(os.environ)


def _run_gcloud_logging(project: str, log_filter: str, limit: int) -> list[dict[str, Any]]:
    return shared._run_logging(
        SimpleNamespace(project=project, log_limit=limit),
        log_filter,
        os.environ,
        _run_gcloud,
        lambda seconds: time.sleep(seconds),
    )


def _target_configuration() -> tuple[list[dict[str, Any]], dict[str, Any]]:
    return checks.target_configuration(os.environ)


def _target_payloads() -> list[dict[str, Any]]:
    return _target_configuration()[0]


def _region_for_service(service: str) -> str:
    return checks.region_for_service(service, os.environ, PROFILE)


def _is_ignorable_monitor_dispatch_capacity_warning(entry: Mapping[str, Any]) -> bool:
    return checks.is_ignorable_monitor_dispatch_capacity_warning(entry, os.environ)


def _is_failure(entry: Mapping[str, Any]) -> bool:
    return checks.is_failure(entry, os.environ, PROFILE)


def _labels(entry: Mapping[str, Any]) -> dict[str, Any]:
    resource = entry.get("resource") or {}
    labels = resource.get("labels") or {}
    return labels if isinstance(labels, dict) else {}


def _summarize(entry: Mapping[str, Any]) -> str:
    labels = _labels(entry)
    target = labels.get("service_name") or labels.get("job_id") or labels.get("job_name")
    status = _status(entry)
    text = re.sub(r"\s+", " ", _entry_text(entry)).strip()
    if len(text) > 180:
        text = text[:177] + "..."
    suffix = f" status={status}" if status is not None else ""
    return f"- {entry.get('timestamp') or '-'} {target or '<unknown>'} severity={entry.get('severity') or '-'}{suffix}{f' {text}' if text else ''}"


def _latest_ready_revision_started_at(project: str, service: str) -> dt.datetime | None:
    return shared._revision_started_at(project, service, _region_for_service(service), _run_gcloud)


def _cloud_run_log_since(project: str, service: str, fallback: dt.datetime) -> dt.datetime:
    try:
        revision_start = _latest_ready_revision_started_at(project, service)
    except RuntimeError:
        print(
            "Unable to resolve latest ready revision for a monitored service; using lookback window.",
            file=sys.stderr,
        )
        return fallback
    return revision_start if revision_start and revision_start > fallback else fallback


def _telegram_secret_project() -> str | None:
    return (
        os.environ.get("RUNTIME_HEARTBEAT_GCP_PROJECT_ID")
        or os.environ.get("RUNTIME_GUARD_GCP_PROJECT_ID")
        or os.environ.get("GCP_PROJECT_ID")
        or os.environ.get("GOOGLE_CLOUD_PROJECT")
    )


def _load_telegram_token_from_secret() -> str:
    secret_name = (os.environ.get("TELEGRAM_TOKEN_SECRET_NAME") or "").strip()
    if not secret_name:
        return ""
    command = ["gcloud", "secrets", "versions", "access", "latest", "--secret", secret_name]
    project = _telegram_secret_project()
    if project:
        command.extend(["--project", project])
    result = _run_gcloud(command)
    if result.returncode != 0:
        print("Unable to read Telegram token from Secret Manager.", file=sys.stderr)
        return ""
    return result.stdout.strip()


def _telegram_token() -> str:
    direct_token = (os.environ.get("TELEGRAM_TOKEN") or os.environ.get("TG_TOKEN") or "").strip()
    return direct_token or _load_telegram_token_from_secret()


def _send_telegram(message: str) -> bool:
    token = _telegram_token()
    targets = [
        (token, chat_id)
        for chat_id in _split_values(os.environ.get("GLOBAL_TELEGRAM_CHAT_ID"))
        if token
    ]
    unique_targets = list(dict.fromkeys(targets))
    if not unique_targets:
        print("No Telegram token/chat configured; unable to send runtime guard alert.", file=sys.stderr)
        return False
    ok = True
    for token_value, chat_id in unique_targets:
        body = urllib.parse.urlencode({
            "chat_id": chat_id,
            "text": message,
            "link_preview_options": json.dumps({"is_disabled": True}),
        }).encode()
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{token_value}/sendMessage", data=body, method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                if response.status >= 400:
                    ok = False
                    print(f"Telegram returned HTTP {response.status}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            ok = False
            print(f"Telegram send failed: {type(exc).__name__}", file=sys.stderr)
    return ok


def _completed(command: Sequence[str], payload: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")


_DEFAULT_LOAD_SERVICES = _load_services
_DEFAULT_RUN_GCLOUD_LOGGING = _run_gcloud_logging
_DEFAULT_LATEST_READY_REVISION_STARTED_AT = _latest_ready_revision_started_at


def _flag_value(command: Sequence[str], flag: str) -> str:
    prefix = f"{flag}="
    for idx, token in enumerate(command):
        if token == flag and idx + 1 < len(command):
            return command[idx + 1]
        if token.startswith(prefix):
            return token[len(prefix):]
    return ""


def _gcloud_runner() -> Callable[[Sequence[str]], subprocess.CompletedProcess[str]]:
    """Delegate directly to _run_gcloud unless legacy test hooks are patched."""
    revision_start: dt.datetime | None = None

    def runner(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        nonlocal revision_start
        command = list(args)
        if _run_gcloud_logging is not _DEFAULT_RUN_GCLOUD_LOGGING and command[1:3] == ["logging", "read"]:
            project = _flag_value(command, "--project")
            limit = int(_flag_value(command, "--limit") or PROFILE.default_log_limit)
            return _completed(command, _run_gcloud_logging(project, command[3], limit))
        if _latest_ready_revision_started_at is not _DEFAULT_LATEST_READY_REVISION_STARTED_AT:
            if command[1:4] == ["run", "services", "describe"]:
                project = _flag_value(command, "--project")
                revision_start = _latest_ready_revision_started_at(project, command[4])
                return _completed(command, {"status": {"latestReadyRevisionName": "__ibkr_guard__"}} if revision_start else {})
            if command[1:4] == ["run", "revisions", "describe"]:
                payload = {"metadata": {"creationTimestamp": _format_timestamp(revision_start)}} if revision_start else {}
                return _completed(command, payload)
        return _run_gcloud(command)

    return runner


class _CompatStdout:
    """Keep the historical success line (comma, not the shared semicolon)."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def write(self, text: str) -> int:
        if text.startswith("Runtime guard OK: "):
            text = text.replace("; successes=", ", successes=")
        return self._stream.write(text)

    def flush(self) -> None:
        flush = getattr(self._stream, "flush", None)
        if flush:
            flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def main() -> int:
    name = (
        os.environ.get("RUNTIME_GUARD_NAME")
        or os.environ.get("GITHUB_REPOSITORY")
        or "Cloud Run"
    )
    if _load_services is _DEFAULT_LOAD_SERVICES:
        options = GuardOptions(name=name)
    else:
        options = GuardOptions(name=name, services=tuple(_load_services()))
    try:
        return run_runtime_guard(
            PROFILE,
            env=os.environ,
            options=options,
            gcloud=_gcloud_runner(),
            sleep=lambda seconds: time.sleep(seconds),
            dedupe=alert_dedupe,
            notifier=_send_telegram,
            stdout=_CompatStdout(sys.stdout),
            stderr=sys.stderr,
        )
    except GuardConfigurationError as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    raise SystemExit(main())
