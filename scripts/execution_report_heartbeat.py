#!/usr/bin/env python3
"""Verify that an expected runtime report was written recently."""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from typing import Any, Mapping
from pathlib import Path

if __package__ in {None, ""}:
    _repo_root = Path(__file__).resolve().parents[1]
    for _path in (_repo_root, _repo_root / "src"):
        if str(_path) not in sys.path:
            sys.path.insert(0, str(_path))

from interactive_brokers_platform.notifications.unified_adapter import enabled as unified_enabled, monitor_message, publish_monitor
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from quant_platform_kit.common._execution_heartbeat_helpers import (
    DEFAULT_ACCEPT_STAGES,
    DEFAULT_ACCEPT_STATUSES,
    DEFAULT_REJECT_EXECUTION_STATUSES,
    DEFAULT_REJECT_STAGES,
    DEFAULT_REJECT_STATUSES,
    EXPECTED_GUARD_PREFIXES,
    QUIET_RECEIPT_OUTCOMES,
    REPORTABLE_EXECUTION_BACKENDS,
    ReportPolicy,
    build_report_globs,
    evaluate_report,
    is_expected_execution_guard,
    is_quiet_report,
    match_report_payload,
    report_execution_backend,
    report_no_op_reason,
    resolve_base_report_uris,
    resolve_required_services,
)
from quant_platform_kit.common.execution_heartbeat_io import (
    base_report_uris,
    cat_gcs_json,
    describe_scheduler_job,
    enabled_value,
    env_bool,
    heartbeat_skip_reason_for_schedule,
    hydrate_runtime_target_schedules,
    list_gcs_objects,
    load_telegram_token_from_secret,
    month_segments,
    notice,
    notification_locale,
    object_updated_at,
    object_uri,
    parse_schedule_day_of_month_field,
    parse_timestamp,
    payload_account_scope,
    payload_matches,
    payload_service_name,
    report_errors,
    report_execution_status,
    report_globs,
    report_notification_failure,
    report_status,
    runtime_target_enabled,
    runtime_target_payload,
    runtime_target_scheduler,
    run_gcloud,
    scheduler_location,
    send_telegram,
    split_values,
    telegram_secret_project,
    write_assessment,
)
from quant_platform_kit.common.execution_heartbeat_runner import (
    hydrate_target_schedules,
    list_report_objects,
    read_report_json,
)
from quant_platform_kit.common.execution_receipts import validate_execution_receipt
from quant_platform_kit.common.operational_notification_localization import (
    format_operational_alert,
)
from quant_platform_kit.common.runtime_heartbeat_policy import (
    _cron_field_values as _cron_field_values,
    _cron_token_value as _cron_token_value,
    cron_matches,
    filter_due_targets,
    filter_services_for_targets,
    load_runtime_targets,
    match_payload_target,
    runtime_target_configuration_has_enabled_targets,
    runtime_target_configuration_present,
    runtime_target_permits_standard_execution,
    target_key,
    target_label,
    target_latest_due_at,
)


# Compatibility re-export for callers that use the assessment helper directly.
_write_assessment = write_assessment
EXPECTED_EXECUTION_GUARD_REASON_PREFIXES = EXPECTED_GUARD_PREFIXES


def _report_execution_backend(payload: Mapping[str, Any]) -> str:
    return report_execution_backend(payload)


def _split_values(raw: str | None) -> list[str]:
    return split_values(raw)


def _env_bool(name: str, default: bool = False) -> bool:
    return env_bool(name, default)


def _notification_locale() -> str:
    return notification_locale()


def _notice(key: str, /, **values: object) -> str:
    return notice(key, **values)


def _enabled_value(value: Any, *, default: bool = True) -> bool:
    return enabled_value(value, default=default)


def _target_runtime_target(target: dict[str, Any]) -> dict[str, Any]:
    runtime_target = target.get("runtime_target") or target.get("runtime_target_json")
    if isinstance(runtime_target, str):
        try:
            runtime_target = json.loads(runtime_target)
        except json.JSONDecodeError:
            runtime_target = {}
    return runtime_target if isinstance(runtime_target, dict) else {}


def _target_account_scope(target: dict[str, Any], runtime_target: dict[str, Any]) -> str:
    for source in (target, runtime_target):
        for key in (
            "account_scope",
            "account_group",
            "account_region",
            "ACCOUNT_GROUP",
            "ACCOUNT_REGION",
        ):
            value = source.get(key)
            if value:
                return str(value).strip()
    return ""


def _target_matches_expected_scope(target: dict[str, Any], runtime_target: dict[str, Any]) -> bool:
    expected_scope = (os.environ.get("RUNTIME_HEARTBEAT_ACCOUNT_SCOPE") or "").strip().lower()
    if not expected_scope:
        return True
    target_scope = _target_account_scope(target, runtime_target).lower()
    return not target_scope or target_scope == expected_scope


def _target_enabled(target: dict[str, Any], runtime_target: dict[str, Any]) -> bool:
    value = target.get("runtime_target_enabled")
    if value is None:
        value = target.get("RUNTIME_TARGET_ENABLED")
    if value is None:
        value = runtime_target.get("runtime_target_enabled")
    return (
        _enabled_value(value, default=True)
        and runtime_target_permits_standard_execution(runtime_target)
    )


def _target_service_values(target: dict[str, Any], runtime_target: dict[str, Any]) -> list[str]:
    for key in ("service", "service_name", "cloud_run_service"):
        value = target.get(key) or runtime_target.get(key)
        if value:
            return _split_values(str(value))
    return []


def _parse_schedule_day_of_month_field(raw: str) -> set[int] | None:
    return parse_schedule_day_of_month_field(raw)


def _scheduler_window_status(
    scheduler: dict[str, Any],
    *,
    since: dt.datetime,
    now: dt.datetime,
) -> tuple[bool, str] | None:
    cron = str(scheduler.get("main_time") or "").strip()
    fields = cron.split()
    if len(fields) != 5:
        return None
    expected_days = _parse_schedule_day_of_month_field(fields[2])
    if not expected_days:
        return None
    timezone_name = str(scheduler.get("timezone") or "UTC").strip() or "UTC"
    try:
        timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        timezone = dt.timezone.utc
        timezone_name = "UTC"
    local_since_date = since.astimezone(timezone).date()
    local_now_date = now.astimezone(timezone).date()
    cursor = local_since_date
    due = False
    while cursor <= local_now_date:
        if cursor.day in expected_days:
            due = True
            break
        cursor += dt.timedelta(days=1)
    day_text = ",".join(str(day) for day in sorted(expected_days))
    reason = (
        f"{timezone_name} date_window={local_since_date.isoformat()}.."
        f"{local_now_date.isoformat()}; expected day(s)={day_text}"
    )
    return due, reason


def _target_scheduler(target: dict[str, Any], runtime_target: dict[str, Any]) -> dict[str, Any]:
    for source in (runtime_target, target):
        scheduler = source.get("scheduler") if isinstance(source, dict) else None
        if isinstance(scheduler, dict):
            return scheduler
    return {}


def _runtime_target_payload() -> dict[str, Any]:
    return runtime_target_payload()


def _runtime_target_enabled() -> bool:
    return runtime_target_enabled()


def _runtime_target_scheduler() -> dict[str, Any]:
    return runtime_target_scheduler()


def _runtime_target_schedule_candidates() -> list[tuple[str, dict[str, Any]]]:
    candidates: list[tuple[str, dict[str, Any]]] = []
    raw_targets = (os.environ.get("CLOUD_RUN_SERVICE_TARGETS_JSON") or "").strip()
    if raw_targets:
        try:
            payload = json.loads(raw_targets)
        except json.JSONDecodeError:
            payload = {}
        targets = payload.get("targets") if isinstance(payload, dict) else payload
        if isinstance(targets, list):
            for target in targets:
                if not isinstance(target, dict):
                    continue
                runtime_target = _target_runtime_target(target)
                if not _target_matches_expected_scope(target, runtime_target):
                    continue
                if not _target_enabled(target, runtime_target):
                    continue
                scheduler = _target_scheduler(target, runtime_target)
                if not scheduler:
                    continue
                services = _target_service_values(target, runtime_target) or [
                    str(runtime_target.get("service_name") or "runtime_target")
                ]
                candidates.extend((service, scheduler) for service in services)
        if isinstance(targets, list):
            return candidates

    runtime_target = _runtime_target_payload()
    if not runtime_target:
        return []
    scheduler = _runtime_target_scheduler()
    if not scheduler:
        return []
    service = str(runtime_target.get("service_name") or "runtime_target")
    return [(service, scheduler)]


def _runtime_target_scheduler_skip_reason(since: dt.datetime, now: dt.datetime) -> str | None:
    candidates = _runtime_target_schedule_candidates()
    if not candidates:
        return None
    if not (os.environ.get("CLOUD_RUN_SERVICE_TARGETS_JSON") or "").strip():
        reason = heartbeat_skip_reason_for_schedule(since, now)
        # Keep the historical single-target wording while delegating the check.
        return reason.replace("runtime scheduler", "runtime target scheduler", 1) if reason else None
    reasons: list[str] = []
    for service, scheduler in candidates:
        status = _scheduler_window_status(scheduler, since=since, now=now)
        if status is None:
            return None
        due, reason = status
        if due:
            return None
        reasons.append(f"{service}: {reason}")
    if not reasons:
        return None
    return "runtime target scheduler main_time is not due today (" + "; ".join(reasons) + ")"


def _parse_timestamp(value: Any, *, require_timezone: bool = False) -> dt.datetime | None:
    return parse_timestamp(value, require_timezone=require_timezone)


def _month_segments(start: dt.datetime, end: dt.datetime) -> list[str]:
    return month_segments(start, end)


def _base_report_uris() -> list[str]:
    return resolve_base_report_uris(os.environ)


def _load_target_service_candidates() -> tuple[list[str], list[str]]:
    targets = load_runtime_targets(os.environ, include_disabled=True)
    enabled_target_services = [
        str(target.get("service") or "").strip()
        for target in targets
        if target.get("enabled") is True
    ]
    disabled_target_services = [
        str(target.get("service") or "").strip()
        for target in targets
        if target.get("enabled") is False
    ]
    return _unique_values(enabled_target_services), _unique_values(disabled_target_services)


def _filter_disabled_services(
    services: list[str],
    enabled_services: list[str],
    disabled_services: list[str],
) -> list[str]:
    if not disabled_services:
        return services
    enabled_service_set = set(enabled_services)
    disabled_service_set = set(disabled_services) - enabled_service_set
    return [service for service in services if service not in disabled_service_set]


def _load_required_service_candidates() -> tuple[list[str], bool]:
    targets = load_runtime_targets(os.environ, include_disabled=True)
    enabled_targets = [target for target in targets if target.get("enabled") is True]
    enabled_services, disabled_services = _load_target_service_candidates()
    explicit_requested = bool(
        _split_values(os.environ.get("RUNTIME_HEARTBEAT_REQUIRED_SERVICES"))
    )
    services = resolve_required_services(
        os.environ,
        enabled_targets,
        explicit_service_override=explicit_requested,
        enabled_services=enabled_services,
        disabled_services=disabled_services,
    )
    return services, explicit_requested


def _load_required_services(
    *,
    project: str | None = None,
    since: dt.datetime | None = None,
    now: dt.datetime | None = None,
) -> list[str]:
    services, _skip_reason, _scheduler_checked = _resolve_required_services(
        project=project,
        since=since,
        now=now,
    )
    return services


def _resolve_required_services(
    *,
    project: str | None = None,
    since: dt.datetime | None = None,
    now: dt.datetime | None = None,
) -> tuple[list[str], str | None, bool]:
    services, explicit = _load_required_service_candidates()
    if explicit and not services:
        return [], "all explicitly required heartbeat services are disabled", False
    if explicit or not services:
        return services, None, False
    if not _env_bool("RUNTIME_HEARTBEAT_SCHEDULER_AWARE", True):
        return services, None, False
    if since is None or now is None:
        return services, None, False
    try:
        due_services = _filter_scheduler_due_services(
            services,
            project=project,
            since=since,
            now=now,
        )
    except RuntimeError as exc:
        print(
            f"Unable to resolve Cloud Scheduler-backed heartbeat services: {exc}; "
            "falling back to all configured services.",
            file=sys.stderr,
        )
        return services, None, False
    if not due_services:
        return (
            [],
            "no configured Cloud Scheduler main job was due in the heartbeat lookback window",
            True,
        )
    return due_services, None, True


def _unique_values(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


def _scheduler_location() -> str:
    return scheduler_location()


def _list_scheduler_jobs(*, project: str | None) -> list[dict[str, Any]]:
    command = [
        "gcloud",
        "scheduler",
        "jobs",
        "list",
        "--location",
        _scheduler_location(),
        "--format=json",
    ]
    if project:
        command.extend(["--project", project])
    result = _run_gcloud(command)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(detail or "gcloud scheduler jobs list failed")
    if not result.stdout.strip():
        return []
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gcloud scheduler jobs list returned invalid JSON: {exc}") from exc
    return payload if isinstance(payload, list) else []


def _describe_scheduler_job(job_name: str, *, project: str | None) -> dict[str, Any] | None:
    return describe_scheduler_job(
        job_name,
        project=project,
        location=_scheduler_location(),
        runner=_run_gcloud,
    )


def _describe_scheduler_jobs_for_services(
    services: list[str],
    *,
    project: str | None,
) -> list[dict[str, Any]]:
    jobs = []
    for service in services:
        for job_name in _scheduler_job_name_candidates(service):
            job = _describe_scheduler_job(job_name, project=project)
            if job:
                jobs.append(job)
                break
    return jobs


def _scheduler_job_name_candidates(service: str) -> list[str]:
    service_name = str(service or "").strip()
    if not service_name:
        return []
    candidates = [f"{service_name}-scheduler"]
    if service_name.endswith("-service"):
        candidates.append(f"{service_name.removesuffix('-service')}-scheduler")
    return _unique_values(candidates)


def _hydrate_runtime_target_schedules(
    targets: list[dict[str, Any]],
    *,
    project: str | None,
) -> list[dict[str, Any]]:
    return hydrate_target_schedules(
        targets,
        project=project,
        env=os.environ,
        describe_job=_describe_scheduler_job,
    )


def _scheduler_job_targets_strategy_run(job: dict[str, Any], service: str) -> bool:
    if str(job.get("state") or "").strip().upper() not in {"", "ENABLED"}:
        return False
    uri = str((job.get("httpTarget") or {}).get("uri") or "").strip()
    if not uri:
        return False
    parsed = urllib.parse.urlparse(uri)
    path = parsed.path or "/"
    if path != "/":
        return False
    service_text = str(service or "").strip().lower()
    return bool(service_text and service_text in parsed.netloc.lower())


def _cron_matches(schedule: str, value: dt.datetime) -> bool:
    if len(str(schedule or "").split()) != 5:
        return False
    return cron_matches(schedule, value)


def _scheduler_job_due_between(
    job: dict[str, Any],
    *,
    since: dt.datetime,
    now: dt.datetime,
) -> bool:
    schedule = str(job.get("schedule") or "").strip()
    if not schedule:
        return False
    try:
        timezone = ZoneInfo(str(job.get("timeZone") or "UTC"))
    except Exception:  # noqa: BLE001
        timezone = dt.timezone.utc

    since_utc = since.astimezone(dt.timezone.utc)
    now_utc = now.astimezone(dt.timezone.utc)
    cursor = since_utc.replace(second=0, microsecond=0)
    if cursor < since_utc:
        cursor += dt.timedelta(minutes=1)
    while cursor <= now_utc:
        if _cron_matches(schedule, cursor.astimezone(timezone)):
            return True
        cursor += dt.timedelta(minutes=1)
    return False


def _filter_scheduler_due_services(
    services: list[str],
    *,
    project: str | None,
    since: dt.datetime,
    now: dt.datetime,
) -> list[str]:
    try:
        jobs = _list_scheduler_jobs(project=project)
    except RuntimeError as exc:
        print(
            f"Unable to list Cloud Scheduler jobs: {exc}; trying named scheduler job lookup.",
            file=sys.stderr,
        )
        jobs = _describe_scheduler_jobs_for_services(services, project=project)
    due_services = []
    for service in services:
        service_jobs = [
            job for job in jobs if _scheduler_job_targets_strategy_run(job, service)
        ]
        if not service_jobs or any(
            _scheduler_job_due_between(job, since=since, now=now)
            for job in service_jobs
        ):
            due_services.append(service)
    return due_services


def _report_globs(since: dt.datetime, now: dt.datetime) -> list[str]:
    return build_report_globs(
        since,
        now,
        env=os.environ,
        base_uris=_base_report_uris(),
    )


def _run_gcloud(args: list[str]) -> subprocess.CompletedProcess[str]:
    return run_gcloud(args)


def _list_gcs_objects(gcs_glob: str, *, project: str | None) -> list[dict[str, Any]]:
    return list_report_objects(gcs_glob, project=project, gcloud=_run_gcloud)


def _cat_gcs_json(uri: str, *, project: str | None) -> dict[str, Any] | None:
    return read_report_json(
        uri,
        project=project,
        gcloud=_run_gcloud,
        allow_empty=True,
    )


def _object_uri(entry: dict[str, Any]) -> str:
    return object_uri(entry)


def _object_updated_at(entry: dict[str, Any]) -> dt.datetime | None:
    return object_updated_at(entry)


def _report_errors(payload: dict[str, Any]) -> list[Any]:
    return report_errors(payload)


def _report_status(payload: dict[str, Any]) -> tuple[str, str]:
    summary = payload.get("summary")
    summary = summary if isinstance(summary, dict) else {}
    stage = str(payload.get("stage") or summary.get("stage") or "").strip()
    return report_status(payload), stage


def _report_notification_failure(payload: dict[str, Any]) -> str:
    return report_notification_failure(payload) or ""


def _report_execution_status(payload: dict[str, Any]) -> str:
    return report_execution_status(payload)


def _report_no_op_reason(payload: dict[str, Any]) -> str:
    return report_no_op_reason(payload)


def _is_expected_execution_guard(execution_status: str, no_op_reason: str) -> bool:
    return is_expected_execution_guard(
        execution_status,
        no_op_reason,
        EXPECTED_EXECUTION_GUARD_REASON_PREFIXES,
    )


def _payload_service_name(payload: dict[str, Any]) -> str:
    return payload_service_name(payload)


def _payload_account_scope(payload: dict[str, Any]) -> str:
    return payload_account_scope(payload)


def _payload_matches(
    payload: dict[str, Any],
    required_services: list[str],
    *,
    required_targets: list[dict[str, Any]] | None = None,
) -> tuple[bool, str, str]:
    return match_report_payload(
        payload,
        required_services,
        expected_platform=(os.environ.get("RUNTIME_HEARTBEAT_REPORT_PLATFORM") or "").strip().lower(),
        expected_scope=(os.environ.get("RUNTIME_HEARTBEAT_ACCOUNT_SCOPE") or "").strip().lower(),
        required_targets=required_targets,
    )


def _report_policy() -> ReportPolicy:
    def values(key: str, default: frozenset[str], *, upper: bool = False) -> frozenset[str]:
        return frozenset(
            value.upper() if upper else value.lower()
            for value in (_split_values(os.environ.get(key)) or default)
        )

    return ReportPolicy(
        accept_statuses=values("RUNTIME_HEARTBEAT_ACCEPT_STATUSES", DEFAULT_ACCEPT_STATUSES),
        reject_statuses=values("RUNTIME_HEARTBEAT_REJECT_STATUSES", DEFAULT_REJECT_STATUSES),
        accept_stages=values("RUNTIME_HEARTBEAT_ACCEPT_STAGES", DEFAULT_ACCEPT_STAGES, upper=True),
        reject_stages=values("RUNTIME_HEARTBEAT_REJECT_STAGES", DEFAULT_REJECT_STAGES, upper=True),
        allow_errors=_env_bool("RUNTIME_HEARTBEAT_ACCEPT_REPORTS_WITH_ERRORS", False),
        require_status=_env_bool("RUNTIME_HEARTBEAT_REQUIRE_STATUS", False),
        guard_prefixes=EXPECTED_EXECUTION_GUARD_REASON_PREFIXES,
        allow_empty_payload=True,
    )


def _is_accepted_report(payload: dict[str, Any]) -> tuple[bool, str]:
    return evaluate_report(payload, _report_policy())


def _market_closed_by_calendar(payload: dict[str, Any]) -> bool:
    """Recheck closure across the run; a producer's fail-closed fallback is not proof."""
    try:
        import pandas_market_calendars as mcal
        timezone = ZoneInfo(str(payload.get("market_timezone") or ""))
        started = _parse_timestamp(payload.get("started_at"), require_timezone=True)
        finished = _parse_timestamp(payload.get("finished_at"), require_timezone=True)
        if started is None or finished is None or finished < started:
            return False
        calendar = mcal.get_calendar(str(payload.get("market_calendar") or ""))
        if str(calendar.tz) != str(timezone):
            return False
        schedule = calendar.schedule(
            start_date=started.astimezone(timezone).date(),
            end_date=finished.astimezone(timezone).date(),
        )
        if len(schedule.index) == 0:
            return True
        for _day, session in schedule.iterrows():
            opened = _parse_timestamp(session.get("market_open"), require_timezone=True)
            closed = _parse_timestamp(session.get("market_close"), require_timezone=True)
            if opened is None or closed is None or closed <= opened:
                return False
            if started < closed and finished >= opened:
                return False
        return True
    except Exception:  # noqa: BLE001 - unreadable calendar must remain visible
        return False


def _pending_scope(scope: Mapping[str, Any]) -> Mapping[str, Any]:
    if str(scope.get("execution_status") or "").strip().lower() != "pending_reconciliation":
        return scope
    return {**scope, "execution_status": "pending"}


def _quiet_payload(payload: dict[str, Any], *, pending_is_known: bool) -> dict[str, Any] | None:
    """Validate the IBKR receipt and translate proven pending evidence."""
    if "execution_receipt" in payload:
        try:
            receipt = validate_execution_receipt(payload["execution_receipt"])
        except (ValueError, TypeError):
            return None
        if receipt["outcome"] in {"failed", "risk_blocked"}:
            return None
        if receipt["outcome"] == "reconciliation_required" and not pending_is_known:
            return None
        if receipt["strategy_profile"] != payload.get("strategy_profile"):
            return None
        raw_platform = payload.get("platform")
        normalized_platform = (
            {
                "interactive_brokers": "ibkr",
                "charles_schwab": "schwab",
            }.get(raw_platform, raw_platform)
            if isinstance(raw_platform, str)
            else raw_platform
        )
        if receipt["platform"] != normalized_platform:
            return None
        if (
            report_status(payload).lower() == "skipped"
            and receipt["outcome"] not in QUIET_RECEIPT_OUTCOMES
        ):
            return None
    adjusted = dict(_pending_scope(payload) if pending_is_known else payload)
    adjusted.pop("execution_receipt", None)
    if pending_is_known:
        for key in ("summary", "diagnostics"):
            scope = payload.get(key)
            if isinstance(scope, Mapping):
                adjusted[key] = _pending_scope(scope)
    return adjusted


def _is_quiet_report(payload: dict[str, Any], *, now: dt.datetime | None = None) -> bool:
    """Quiet a complete healthy receipt without duplicating the business notification."""
    from interactive_brokers_platform.notifications.unified_adapter import verified_pending_summary

    adjusted = _quiet_payload(payload, pending_is_known=verified_pending_summary(payload))
    if adjusted is None:
        return False
    return is_quiet_report(
        adjusted,
        now=now,
        market_closed_checker=_market_closed_by_calendar,
    )



def _telegram_secret_project() -> str | None:
    return telegram_secret_project()


def _load_telegram_token_from_secret() -> str:
    secret_name = (os.environ.get("TELEGRAM_TOKEN_SECRET_NAME") or "").strip()
    return (
        load_telegram_token_from_secret(secret_name, runner=_run_gcloud) or ""
    )


def _telegram_token() -> str:
    for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_TOKEN", "TG_TOKEN"):
        if token := os.environ.get(name, "").strip():
            return token
    return _load_telegram_token_from_secret()




_TELEGRAM_ERROR_BODY_MAX_BYTES = 64 * 1024  # Mirrors QPK Telegram retry body cap for test parity.


def _send_telegram(message: str, *, retry_429_once: bool = False) -> bool:
    return send_telegram(
        message,
        retry_429_once=retry_429_once,
        urlopen=urllib.request.urlopen,
        sleep=time.sleep,
        env={
            "TELEGRAM_TOKEN": _telegram_token(),
            "GLOBAL_TELEGRAM_CHAT_ID": os.getenv("GLOBAL_TELEGRAM_CHAT_ID", ""),
        },
    )


def _notify_normal_heartbeat(name: str, detail: str, *, quiet_eligible: bool = True,
                             reports=None, now=None) -> bool:
    if reports:
        if any(not (item[1] if isinstance(item, tuple) else quiet_eligible) for item in reports):
            message = format_operational_alert(
                locale=_notification_locale(), alert_type="execution_report_heartbeat", name=name,
                issues=["运行检查证据待核对" if _notification_locale() == "zh" else "Runtime check evidence needs review"],
                technical_details=[detail],
            )
            print(message)
        # No-due/closed-session observations do not invent an actual run.
        coverage_confirmed = True
        for observation in reports or ():
            report, report_quiet = observation if isinstance(observation, tuple) else (observation, quiet_eligible)
            from interactive_brokers_platform.notifications.unified_adapter import receipt_notification_kind
            kind = receipt_notification_kind(report, quiet_eligible=report_quiet)
            confirmed = publish_monitor(kind=kind, report=report, now=now,
                            send=lambda: _send_telegram(monitor_message(kind)),
                            send_error=lambda: _send_telegram(
                                "⚠️ 汇总候选写入未确认；请检查候选存储及运行记录。" if _notification_locale() == "zh"
                                else "⚠️ Digest candidate write unconfirmed; check candidate storage and run records."))
            if confirmed is not True:
                coverage_confirmed = False
        return coverage_confirmed
    if quiet_eligible:
        return True
    message = format_operational_alert(
        locale=_notification_locale(), alert_type="execution_report_heartbeat", name=name,
        issues=["运行检查证据待核对" if _notification_locale() == "zh" else "Runtime check evidence needs review"],
        technical_details=[detail],
    )
    if not _send_telegram(message):
        raise RuntimeError("Execution report heartbeat summary was not acknowledged")
    return True


def _no_due_detail() -> str:
    reason = (
        "休市或非计划日："
        if _notification_locale() == "zh"
        else "Market closed or no run scheduled: "
    )
    return reason + _notice("heartbeat_no_scheduled_window_due")


def main(now: dt.datetime | None = None) -> int:
    project = (
        os.environ.get("RUNTIME_HEARTBEAT_GCP_PROJECT_ID")
        or os.environ.get("GCP_PROJECT_ID")
        or os.environ.get("GOOGLE_CLOUD_PROJECT")
    )
    name = os.environ.get("RUNTIME_HEARTBEAT_NAME") or os.environ.get("GITHUB_REPOSITORY") or "runtime"
    raw_target_enabled = (os.environ.get("RUNTIME_TARGET_ENABLED") or "").strip()
    explicit_disabled = bool(raw_target_enabled) and not _enabled_value(raw_target_enabled, default=True)
    if explicit_disabled or (
        not _runtime_target_enabled()
        and not runtime_target_configuration_has_enabled_targets(os.environ)
    ):
        print(f"Execution report heartbeat skipped for {name}: runtime target is disabled")
        return 0
    if (
        runtime_target_configuration_present(os.environ)
        and not runtime_target_configuration_has_enabled_targets(os.environ)
    ):
        print(
            f"Execution report heartbeat skipped for {name}: "
            "no enabled runtime target matches this heartbeat"
        )
        return 0
    lookback_hours = float(os.environ.get("RUNTIME_HEARTBEAT_LOOKBACK_HOURS") or "36")
    max_reports = int(os.environ.get("RUNTIME_HEARTBEAT_MAX_REPORTS_TO_READ") or "20")
    fail_workflow = _env_bool("RUNTIME_HEARTBEAT_FAIL_WORKFLOW_ON_ALERT", True)

    now = now or dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    now = now.astimezone(dt.timezone.utc)
    since = now - dt.timedelta(hours=lookback_hours)
    schedule_since = max(since, now.replace(hour=0, minute=0, second=0, microsecond=0))
    runtime_targets = load_runtime_targets(os.environ)
    try:
        runtime_targets = _hydrate_runtime_target_schedules(
            runtime_targets,
            project=project,
        )
    except RuntimeError as exc:
        message = format_operational_alert(
            locale=_notification_locale(),
            alert_type="execution_report_heartbeat",
            name=name,
            context={"lookback_hours": lookback_hours},
            issues=[_notice("heartbeat_scheduler_policy_error")],
            technical_details=[str(exc)],
        )
        print(message)
        if unified_enabled():
            publish_monitor(kind="real_error", now=now, send=lambda: _send_telegram(monitor_message("real_error")))
        else:
            _send_telegram(message)
        return 1 if fail_workflow else 0
    publication_grace_minutes = float(
        os.environ.get("RUNTIME_HEARTBEAT_PUBLICATION_GRACE_MINUTES") or "30"
    )
    if publication_grace_minutes < 0:
        raise ValueError("RUNTIME_HEARTBEAT_PUBLICATION_GRACE_MINUTES must be non-negative")
    due_targets, target_schedule_evaluated = filter_due_targets(
        runtime_targets,
        since=schedule_since,
        now=now,
        market_aware=_env_bool("RUNTIME_HEARTBEAT_MARKET_AWARE", True),
        publication_grace=dt.timedelta(minutes=publication_grace_minutes),
    )
    if runtime_targets and target_schedule_evaluated and not due_targets:
        target_names = ", ".join(target_label(target) for target in runtime_targets)
        schedule_reason = _runtime_target_scheduler_skip_reason(schedule_since, now)
        print(
            f"Execution report heartbeat skipped for {name}: "
            + (
                schedule_reason
                or "no runtime target main schedule was due on an open market session "
                f"({target_names})"
            )
        )
        _notify_normal_heartbeat(name, _no_due_detail())
        return 0
    if not runtime_targets:
        runtime_target_skip_reason = _runtime_target_scheduler_skip_reason(schedule_since, now)
        if runtime_target_skip_reason:
            print(f"Execution report heartbeat skipped for {name}: {runtime_target_skip_reason}")
            _notify_normal_heartbeat(name, _no_due_detail())
            return 0

    required_services, scheduler_skip_reason, _scheduler_checked = _resolve_required_services(
        project=project,
        since=schedule_since,
        now=now,
    )
    if scheduler_skip_reason:
        print(f"Execution report heartbeat skipped for {name}: {scheduler_skip_reason}")
        return 0
    if due_targets:
        required_services = filter_services_for_targets(
            required_services,
            due_targets,
            all_targets=runtime_targets,
        )
    required_targets = [
        target
        for target in due_targets
        if not required_services or str(target.get("service") or "").strip() in required_services
    ]
    required_keys = [target_key(target) for target in required_targets]
    required_labels = {
        target_key(target): target_label(target)
        for target in required_targets
    }
    required_due_at = {
        target_key(target): due_at
        for target in required_targets
        if (due_at := target_latest_due_at(target)) is not None
    }
    target_services = {
        str(target.get("service") or "").strip()
        for target in required_targets
    }
    for service in required_services:
        if service not in target_services:
            required_keys.append(service)
            required_labels[service] = service
    if required_keys:
        max_reports = max(max_reports, min(200, len(required_keys) * 4))
    globs = _report_globs(since, now)
    if not globs:
        raise SystemExit("No heartbeat GCS report URI configured")

    objects: dict[str, tuple[str, dt.datetime]] = {}
    list_errors = []
    for gcs_glob in globs:
        try:
            for entry in _list_gcs_objects(gcs_glob, project=project):
                uri = _object_uri(entry)
                updated = _object_updated_at(entry)
                if uri and updated and updated >= since:
                    objects[uri] = (uri, updated)
        except RuntimeError as exc:
            list_errors.append(f"{gcs_glob}: {exc}")

    sorted_objects = sorted(objects.values(), key=lambda item: item[1], reverse=True)
    accepted: list[tuple[str, dt.datetime, str, str]] = []
    accepted_by_service: dict[str, tuple[str, dt.datetime, str, str]] = {}
    inspected = []
    quiet_by_service = {}
    quiet_reports = []
    accepted_payloads = []
    visible_report_details = []
    read_incomplete = False
    latest_report_seen = set()
    latest_services_seen = set()
    unreadable_objects = []
    latest_report_issues = []
    for uri, updated in sorted_objects[:max_reports]:
        payload = _cat_gcs_json(uri, project=project)
        if payload is None:
            unreadable_objects.append(updated)
            inspected.append(f"- {updated.isoformat()} {uri} unreadable")
            continue
        matches, service_name, filter_reason = _payload_matches(
            payload,
            required_services,
            required_targets=required_targets,
        )
        if not matches:
            raw_service = _payload_service_name(payload)
            known_services = set(required_services) | target_services
            if raw_service in known_services and raw_service not in latest_services_seen:
                latest_services_seen.add(raw_service)
                latest_report_issues.append(f"{raw_service}: conflicting report identity ({filter_reason})")
            inspected.append(f"- {updated.isoformat()} {uri} skipped {filter_reason}")
            continue
        latest_due_at = required_due_at.get(service_name)
        if latest_due_at is not None and updated < latest_due_at:
            inspected.append(
                f"- {updated.isoformat()} {uri} skipped "
                f"predates latest due schedule {latest_due_at.isoformat()}"
            )
            continue
        ok, reason = _is_accepted_report(payload)
        latest_services_seen.add(_payload_service_name(payload))
        is_latest_report = service_name not in latest_report_seen
        if is_latest_report:
            latest_report_seen.add(service_name)
            if not ok:
                latest_report_issues.append(f"{service_name or name}: {reason}")
        inspected.append(f"- {updated.isoformat()} {uri} {reason}")
        if ok and is_latest_report:
            quiet = _is_quiet_report(payload, now=now)
            freshness_detail = ""
            if quiet and latest_due_at is not None:
                finished_at = _parse_timestamp(payload.get("finished_at"), require_timezone=True)
                if finished_at is None or finished_at < latest_due_at:
                    quiet = False
                    freshness_detail = "; payload finished_at predates latest due schedule"
            if not quiet:
                visible_report_details.append(
                    f"{service_name or name}: execution_status={_report_execution_status(payload) or 'unconfirmed'}; {reason}{freshness_detail}"
                )
            accepted_payloads.append((payload, quiet))
            execution_backend = _report_execution_backend(payload)
            if required_keys:
                quiet_by_service.setdefault(service_name, quiet)
                accepted_by_service.setdefault(
                    service_name,
                    (uri, updated, reason, execution_backend),
                )
            else:
                accepted.append((uri, updated, reason, execution_backend))
                quiet_reports.append(quiet)

    read_incomplete = bool(unreadable_objects)
    if (
        required_keys
        and all(key in accepted_by_service and quiet_by_service.get(key) for key in required_keys)
        and not latest_report_issues
    ):
        latest_complete_floor = min(accepted_by_service[key][1] for key in required_keys)
        read_incomplete = any(updated >= latest_complete_floor for updated in unreadable_objects)

    if required_keys:
        missing = [key for key in required_keys if key not in accepted_by_service]
        if not missing and not list_errors and not read_incomplete and not latest_report_issues:
            details = ", ".join(
                f"{required_labels[key]}@{accepted_by_service[key][1].isoformat()} "
                f"backend={accepted_by_service[key][3]}"
                for key in required_keys
            )
            if visible_report_details:
                details += "; " + "; ".join(visible_report_details)
            print(f"Execution report heartbeat OK for {name}: {details}")
            notified = _notify_normal_heartbeat(
                name, _notice("heartbeat_accepted_report", detail=details) if all(quiet_by_service[key] for key in required_keys) else details,
                quiet_eligible=all(quiet_by_service[key] for key in required_keys),
                reports=accepted_payloads, now=now,
            )
            return 0 if notified or not fail_workflow else 1
    if accepted and not list_errors and not read_incomplete and not latest_report_issues:
        uri, updated, reason, execution_backend = accepted[0]
        print(
            f"Execution report heartbeat OK for {name}: {reason}, updated={updated.isoformat()}, "
            f"backend={execution_backend}, uri={uri}"
        )
        notified = _notify_normal_heartbeat(
            name,
            _notice("heartbeat_accepted_report", detail=f"{reason}@{updated.isoformat()}") if all(quiet_reports) else "; ".join(visible_report_details),
            quiet_eligible=all(quiet_reports),
            reports=accepted_payloads, now=now,
        )
        return 0 if notified or not fail_workflow else 1

    issues = []
    technical_details = list(latest_report_issues)
    if read_incomplete or latest_report_issues:
        issues.append(_notice("heartbeat_no_acceptable_report", count=min(len(sorted_objects), max_reports)))
    if list_errors:
        issues.append(_notice("heartbeat_list_failed"))
        technical_details.extend(list_errors[:3])
    if not sorted_objects:
        issues.append(_notice("heartbeat_no_recent_report", lookback_hours=f"{lookback_hours:g}"))
    elif required_keys:
        missing = [key for key in required_keys if key not in accepted_by_service]
        issues.append(
            _notice(
                "heartbeat_missing_acceptable_report",
                targets=", ".join(required_labels[key] for key in missing),
            )
        )
    else:
        issues.append(
            _notice(
                "heartbeat_no_acceptable_report",
                count=min(len(sorted_objects), max_reports),
            )
        )

    run_url = ""
    if os.environ.get("GITHUB_SERVER_URL") and os.environ.get("GITHUB_REPOSITORY") and os.environ.get("GITHUB_RUN_ID"):
        run_url = (
            f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"
            f"/actions/runs/{os.environ['GITHUB_RUN_ID']}"
        )
    message = format_operational_alert(
        locale=_notification_locale(),
        alert_type="execution_report_heartbeat",
        name=name,
        context={"lookback_hours": f"{lookback_hours:g}"},
        issues=issues,
        recent_reports=inspected[:max_reports],
        technical_details=technical_details,
        workflow_url=run_url,
    )
    print(message)
    if unified_enabled():
        kind = "receipt_missing" if not sorted_objects else "receipt_unacceptable"
        if sorted_objects and not latest_report_issues and not list_errors and not read_incomplete:
            kind = "receipt_stale"
        targets = [_target_runtime_target(target) for target in required_targets] or [None]
        for target in targets:
            publish_monitor(kind=kind, target=target, now=now,
                            send=lambda: _send_telegram(monitor_message(kind)))
    else:
        _send_telegram(message[:3900])
    return 1 if fail_workflow else 0


if __name__ == "__main__":
    raise SystemExit(main())

