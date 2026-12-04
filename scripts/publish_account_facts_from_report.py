"""Project an archived IBKR runtime report and optionally publish one record.

The projection function is pure. The workflow-only CLI reads one report from a
fixed GCS prefix and makes a single POST only when explicitly enabled.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath
import subprocess
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

_SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from interactive_brokers_platform.application.account_facts_projection import (
    POSITIONS_KEYS,
    POSITIONS_SCOPE,
    SNAPSHOT_SCHEMA,
    _ACCOUNT_ID,
    _CURRENCY,
    _DECIMAL_TEXT,
    _RUNTIME_TARGET_MISMATCH_FIELDS,
    _ProjectionError,
    _decimal_text,
    _observed_timestamp,
    _project_positions,
    _safe_mismatched_fields,
)
from interactive_brokers_platform.application.account_facts_target_config import (
    ADDITIONAL_TARGETS as IBKR_ACCOUNT_FACTS_ADDITIONAL_TARGETS,
    ADDITIONAL_TARGET_CONFIG_KEYS as _ADDITIONAL_TARGET_CONFIG_KEYS,
    AccountFactsTargetConfigError,
    account_selector,
    parse_additional_target_configs,
    single_line_text,
)


HISTORY_SCHEMA = "ibkr_account_snapshot_history.v1"
RUNTIME_REPORT_SCHEMA = "runtime_report.v1"
SOURCE_BINDING_KIND = "deployment_runtime_account"
IBKR_ACCOUNT_FACTS_SYNC_TOKEN_ENV = "IBKR_ACCOUNT_FACTS_SYNC_TOKEN"
try:
    from scripts.console_config import console_base_url
except ModuleNotFoundError:
    from console_config import console_base_url  # type: ignore[no-redef]


IBKR_ACCOUNT_FACTS_SYNC_URL = console_base_url() + "/api/account-facts/sync"
IBKR_ACCOUNT_FACTS_USER_AGENT = "QSL-IBKR-AccountFacts/1.0"
IBKR_ACCOUNT_FACTS_MAX_AGE = timedelta(hours=36)
IBKR_ACCOUNT_FACTS_INGRESS_DIAGNOSTIC_TARGET = "ingress-diagnostic"
IBKR_ACCOUNT_FACTS_PRIMARY_TARGET = "primary-live"
IBKR_ACCOUNT_FACTS_ADDITIONAL_TARGETS_JSON_ENV = "IBKR_ACCOUNT_FACTS_ADDITIONAL_TARGETS_JSON"
_INGRESS_DIAGNOSTIC_BODY = b"{}"
_INGRESS_DIAGNOSTIC_ERROR = "invalid_account_facts_history"
_REPORT_RUN_ID = re.compile(r"^\d{8}T\d{6}Z\.json$")
_REPORT_LIST_LIMIT = 2048
_REPORT_READ_LIMIT = 64  # Covers hourly normal skips within the unchanged 36h freshness window.
_REPORT_MAX_BYTES = 8 * 1024 * 1024
_ALLOWED_CASH_TAGS = frozenset(
    {"$LEDGER-CashBalance", "$LEDGER-TotalCashBalance", "CashBalance", "TotalCashBalance", "SettledCash"}
)
_TARGET_ID = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
_QRS_ACCOUNT_FACTS_ERROR_CODES = frozenset(
    {
        "account_facts_account_unattributed",
        "account_facts_binding_mismatch",
        "account_facts_binding_unmatched",
        "account_facts_bindings_missing",
        "account_facts_caller_identity_forbidden",
        "account_facts_disabled",
        "account_facts_future_observation",
        "account_facts_history_extension_unsupported",
        "account_facts_identity_mismatch",
        "account_facts_observation_window",
        "account_facts_platform_unsupported",
        "account_facts_stored_invalid",
        "account_facts_store_unavailable",
        "account_facts_sync_token_ambiguous",
        "account_facts_sync_token_invalid",
        "account_facts_sync_token_not_configured",
        "account_facts_sync_token_platform_mismatch",
        "account_facts_target_mismatch",
        "duplicate_account_facts_binding",
        "external_flow_disabled",
        "invalid_account_facts_account",
        "invalid_account_facts_balances",
        "invalid_account_facts_bindings",
        "invalid_account_facts_cash",
        "invalid_account_facts_date",
        "invalid_account_facts_history",
        "invalid_account_facts_money_magnitude",
        "invalid_account_facts_money_scale",
        "invalid_account_facts_scope",
        "invalid_account_facts_source_binding",
        "invalid_account_facts_stored",
        "invalid_account_facts_target",
        "invalid_account_facts_time",
        "unsupported_account_facts_action",
    }
)
_HTTP_ERROR_BODY_LIMIT = 16 * 1024


def _projection_error_result(exc: _ProjectionError) -> dict[str, Any]:
    result: dict[str, Any] = {"status": "skipped", "reason": exc.reason}
    if exc.reason == "runtime_target_mismatch" and exc.mismatched_fields:
        result["mismatched_fields"] = exc.mismatched_fields
    return result


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _selector(value: object) -> tuple[str, ...]:
    return account_selector(value)


def _exact_text(value: object) -> str:
    return value if isinstance(value, str) and value and value == value.strip() else ""


def _stable_binding_enabled() -> bool:
    return os.environ.get("IBKR_ACCOUNT_FACTS_STABLE_BINDING", "").strip().lower() == "true"


def _allow_unpinned_revision() -> bool:
    return os.environ.get("IBKR_ACCOUNT_FACTS_ALLOW_UNPINNED_REVISION", "").strip().lower() == "true"


def _is_service_runtime_revision(revision: str, service_name: str) -> bool:
    """Match Cloud Run serving-revision contract: ``<service>-<suffix>``, <= 63 chars, ending in [a-z0-9].

    Defense-in-depth alongside exact ``service_name`` equality on the report
    envelope (which rejects sibling services whose names extend ``service_name``).
    """
    if not service_name or not revision or len(revision) > 63:
        return False
    return (
        re.fullmatch(
            re.escape(service_name) + r"-(?:[a-z0-9]|[a-z0-9][a-z0-9-]*[a-z0-9])",
            revision,
            re.ASCII,
        )
        is not None
    )


def _required_private_setting(name: str) -> str:
    value = _exact_text(os.environ.get(name))
    if not value:
        raise _ProjectionError("target_config_unavailable")
    return value


def _expected_account_selector() -> tuple[str, ...]:
    raw = _required_private_setting("IBKR_ACCOUNT_FACTS_ACCOUNT_SELECTOR_JSON")
    try:
        selector = _selector(json.loads(raw))
    except (json.JSONDecodeError, TypeError):
        raise _ProjectionError("target_config_invalid") from None
    if len(selector) != 1 or selector[0].lower() == "default":
        raise _ProjectionError("target_config_invalid")
    return selector


def _single_line_text(value: object) -> str:
    return single_line_text(value)


def _additional_target_configs(raw: str) -> dict[str, dict[str, Any]]:
    try:
        return parse_additional_target_configs(raw)
    except AccountFactsTargetConfigError:
        raise _ProjectionError("target_config_invalid") from None


def additional_target_environment(target: str) -> dict[str, str]:
    """Resolve one fixed slot into the existing publisher environment contract."""
    raw = os.environ.get(IBKR_ACCOUNT_FACTS_ADDITIONAL_TARGETS_JSON_ENV)
    if not isinstance(raw, str) or not raw:
        raise _ProjectionError("target_config_unavailable")
    configs = _additional_target_configs(raw)
    if target not in configs:
        raise _ProjectionError("target_config_invalid")
    config = configs[target]
    _reject_primary_target_duplicates(configs)
    project_id = config["project_id"]
    environment = {
        "GCP_PROJECT_ID": project_id,
        "IBKR_ACCOUNT_FACTS_PROJECT_ID": project_id,
        "IBKR_ACCOUNT_FACTS_TARGET": target,
        "IBKR_ACCOUNT_FACTS_REPORT_PREFIX": config["report_prefix"],
        "IBKR_ACCOUNT_FACTS_TARGET_ID": config["target_id"],
        "IBKR_ACCOUNT_FACTS_SERVICE_NAME": config["service_name"],
        "IBKR_ACCOUNT_FACTS_RUNTIME_REVISION": config["runtime_revision"],
        "IBKR_ACCOUNT_FACTS_ACCOUNT_SCOPE": config["account_scope"],
        "IBKR_ACCOUNT_FACTS_ACCOUNT_SELECTOR_JSON": json.dumps(
            config["account_selector"], separators=(",", ":")
        ),
        "IBKR_ACCOUNT_FACTS_DEPLOYMENT_SELECTOR": config["deployment_selector"],
    }
    if environment["GCP_PROJECT_ID"] != environment["IBKR_ACCOUNT_FACTS_PROJECT_ID"]:
        raise _ProjectionError("target_config_invalid")
    return environment


def additional_project_environment(target: str) -> dict[str, str]:
    """Resolve and validate the selected project without exporting account identity."""
    raw = os.environ.get(IBKR_ACCOUNT_FACTS_ADDITIONAL_TARGETS_JSON_ENV)
    if not isinstance(raw, str) or not raw:
        raise _ProjectionError("target_config_unavailable")
    configs = _additional_target_configs(raw)
    if target not in configs:
        raise _ProjectionError("target_config_invalid")
    _reject_primary_target_duplicates(configs)
    project_id = configs[target]["project_id"]
    environment = {
        "GCP_PROJECT_ID": project_id,
        "IBKR_ACCOUNT_FACTS_PROJECT_ID": project_id,
    }
    if environment["GCP_PROJECT_ID"] != environment["IBKR_ACCOUNT_FACTS_PROJECT_ID"]:
        raise _ProjectionError("target_config_invalid")
    return environment


def _reject_primary_target_duplicates(configs: Mapping[str, Mapping[str, Any]]) -> None:
    primary_selector = _expected_account_selector()
    primary_target_id = _required_private_setting("IBKR_ACCOUNT_FACTS_TARGET_ID")
    primary_prefix = _required_private_setting("IBKR_ACCOUNT_FACTS_REPORT_PREFIX")
    try:
        parsed_primary_prefix = urlsplit(primary_prefix)
    except ValueError:
        raise _ProjectionError("target_config_invalid") from None
    primary_prefix_identity = (
        parsed_primary_prefix.scheme,
        parsed_primary_prefix.netloc,
        parsed_primary_prefix.path.rstrip("/"),
    )
    for config in configs.values():
        selected_prefix = urlsplit(config["report_prefix"])
        if (
            tuple(config["account_selector"]) == primary_selector
            or config["target_id"] == primary_target_id
            or (
                selected_prefix.scheme,
                selected_prefix.netloc,
                selected_prefix.path.rstrip("/"),
            )
            == primary_prefix_identity
        ):
            raise _ProjectionError("target_config_invalid")


def export_additional_target_to_github_env(target: str, env_path: str) -> None:
    environment = additional_project_environment(target)
    if not env_path:
        raise _ProjectionError("target_config_unavailable")
    print(f"::add-mask::{environment['GCP_PROJECT_ID']}")
    with open(env_path, "a", encoding="utf-8") as handle:
        for key, value in environment.items():
            if "\n" in value or "\r" in value:
                raise _ProjectionError("target_config_invalid")
            handle.write(f"{key}={value}\n")


def _source_report_uri(uri: str, expected_prefix: str) -> str:
    try:
        parsed_uri = urlsplit(uri)
        parsed_prefix = urlsplit(expected_prefix)
        if (
            parsed_uri.scheme != "gs"
            or not parsed_uri.netloc
            or parsed_uri.query
            or parsed_uri.fragment
            or parsed_prefix.scheme != "gs"
            or not parsed_prefix.netloc
            or parsed_prefix.query
            or parsed_prefix.fragment
            or parsed_uri.netloc != parsed_prefix.netloc
        ):
            raise ValueError
        prefix_path = parsed_prefix.path.rstrip("/")
        if not prefix_path or not parsed_uri.path.startswith(prefix_path + "/"):
            raise ValueError
        return uri
    except ValueError:
        raise _ProjectionError("report_provenance_invalid") from None


def _bound_source_id(
    *,
    project_id: str,
    service_name: str,
    runtime_revision: str,
    account_scope: str,
    account_selector: tuple[str, ...],
    deployment_selector: str,
) -> str:
    canonical_binding = {
        "account_scope": account_scope,
        "account_selector": list(account_selector),
        "deployment_selector": deployment_selector,
        "project_id": project_id,
        "runtime_revision": runtime_revision,
        "service_name": service_name,
    }
    canonical = json.dumps(
        canonical_binding,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _stable_bound_source_id(
    *,
    project_id: str,
    service_name: str,
    account_scope: str,
    account_selector: tuple[str, ...],
    deployment_selector: str,
) -> str:
    """Revision-independent stable binding ID (decouples mutable Cloud Run revisions from 409 lock)."""
    canonical_binding = {
        "account_scope": account_scope,
        "account_selector": list(account_selector),
        "deployment_selector": deployment_selector,
        "project_id": project_id,
        "service_name": service_name,
    }
    canonical = json.dumps(
        canonical_binding,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def prepare_sync_payload(
    body: Mapping[str, Any], *, include_positions: bool = False,
) -> dict[str, Any]:
    """Keep only receiver fields from an already validated archive projection."""
    allowed = {
        "schema_version", "snapshot_schema_version", "account_scope", "target_id",
        "source_binding", "observed_started_at", "observed_finished_at",
        "snapshot_atomic", "observation_date", "broker_reported_balances", "cash",
        "account_ids",
    }
    if include_positions is True:
        allowed.update(POSITIONS_KEYS)
    return {key: value for key, value in body.items() if key in allowed}


def _project_cash(value: object) -> list[dict[str, str]]:
    if not isinstance(value, list) or not value:
        raise _ProjectionError("account_facts_invalid")
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, Mapping):
            raise _ProjectionError("account_facts_invalid")
        currency = item.get("currency")
        cash_balance = item.get("cash_balance")
        source_tag = item.get("source_tag")
        if (
            not isinstance(currency, str)
            or _CURRENCY.fullmatch(currency) is None
            or currency in seen
            or not isinstance(source_tag, str)
            or source_tag not in _ALLOWED_CASH_TAGS
        ):
            raise _ProjectionError("account_facts_invalid")
        seen.add(currency)
        rows.append(
            {
                "currency": currency,
                "cash_balance": _decimal_text(cash_balance),  # type: ignore[arg-type]
                "source_tag": source_tag,
            }
        )
    return rows


def project_ibkr_account_facts_history(
    report: Mapping[str, Any],
    *,
    target_id: str,
    expected_report_prefix: str,
    source_report_uri: str,
    expected_project_id: str,
    expected_service_name: str,
    expected_runtime_revision: str,
    expected_account_scope: str,
    expected_account_selector: Sequence[str] | str,
    expected_deployment_selector: str,
    stable_binding: bool = False,
    allow_unpinned_revision: bool = False,
) -> dict[str, Any]:
    """Return one stable history record or a fixed, amount-free skip reason."""
    try:
        return _project_ibkr_account_facts_history(
            report,
            target_id=target_id,
            expected_report_prefix=expected_report_prefix,
            source_report_uri=source_report_uri,
            expected_project_id=expected_project_id,
            expected_service_name=expected_service_name,
            expected_runtime_revision=expected_runtime_revision,
            expected_account_scope=expected_account_scope,
            expected_account_selector=expected_account_selector,
            expected_deployment_selector=expected_deployment_selector,
            stable_binding=stable_binding,
            allow_unpinned_revision=allow_unpinned_revision,
        )
    except _ProjectionError as exc:
        return _projection_error_result(exc)


def publish_ibkr_account_facts_history(
    report: Mapping[str, Any],
    *,
    now: datetime,
    source_report_uri: str,
    sync_url: str,
    sync_token: str,
    include_positions: bool = False,
    **expected: Any,
) -> dict[str, Any]:
    """Validate one fresh stored report and POST it exactly once."""
    try:
        if now.tzinfo is None or now.utcoffset() is None:
            raise _ProjectionError("observation_invalid")
        facts = report.get("summary", {}).get("account_facts") if isinstance(report.get("summary"), Mapping) else None
        if not isinstance(facts, Mapping):
            raise _ProjectionError("account_facts_invalid")
        observed = _observed_timestamp(facts.get("observed_at"))
        current = now.astimezone(timezone.utc)
        if observed < current - IBKR_ACCOUNT_FACTS_MAX_AGE or observed > current + timedelta(minutes=5):
            return {
                "status": "skipped",
                "reason": "observation_stale",
                "age_seconds": (current - observed).total_seconds(),
                "direction": "too_old" if observed < current else "future",
            }
        endpoint = urlsplit(_text(sync_url))
        if (
            _text(sync_url) != IBKR_ACCOUNT_FACTS_SYNC_URL
            or endpoint.scheme != "https"
            or endpoint.netloc != urlsplit(IBKR_ACCOUNT_FACTS_SYNC_URL).netloc
            or endpoint.path != "/api/account-facts/sync"
            or endpoint.username is not None
            or endpoint.password is not None
            or endpoint.query
            or endpoint.fragment
        ):
            raise _ProjectionError("publish_target_invalid")
        if not _text(sync_token):
            raise _ProjectionError("publish_auth_unavailable")
        projected = project_ibkr_account_facts_history(
            report,
            source_report_uri=source_report_uri,
            **expected,
        )
        if projected.get("status") == "skipped":
            return projected
        body = json.dumps(
            prepare_sync_payload(projected, include_positions=include_positions),
            ensure_ascii=True, separators=(",", ":")
        ).encode("utf-8")
        request = Request(
            _text(sync_url),
            data=body,
            headers={
                "Authorization": f"Bearer {_text(sync_token)}",
                "Content-Type": "application/json",
                "User-Agent": IBKR_ACCOUNT_FACTS_USER_AGENT,
            },
            method="POST",
        )
        opener = build_opener(_NoRedirect())
        try:
            with opener.open(request, timeout=15) as response:
                if not 200 <= response.status < 300:
                    return _publish_failed(
                        stage="http_response",
                        category="http_status",
                        http_status=_numeric_http_status(response.status),
                        qrs_error_code="unknown",
                    )
                response_body = response.read(_HTTP_ERROR_BODY_LIMIT + 1)
                if not isinstance(response_body, bytes) or len(response_body) > _HTTP_ERROR_BODY_LIMIT:
                    return _publish_failed(
                        stage="http_response",
                        category="response_invalid",
                        http_status=_numeric_http_status(response.status),
                    )
                try:
                    response_payload = json.loads(response_body)
                except (json.JSONDecodeError, TypeError):
                    return _publish_failed(
                        stage="http_response",
                        category="response_invalid",
                        http_status=_numeric_http_status(response.status),
                    )
                if (
                    not isinstance(response_payload, Mapping)
                    or response_payload.get("ok") is not True
                    or response_payload.get("stored") is not True
                    or not isinstance(response_payload.get("unchanged"), bool)
                ):
                    return _publish_failed(
                        stage="http_response",
                        category="response_invalid",
                        http_status=_numeric_http_status(response.status),
                    )
                if response_payload["unchanged"]:
                    return {"status": "unchanged", "reason": "observation_unchanged"}
                # The receiver already returns the accepted observation time.
                # Keep publishing semantics unchanged if an older receiver omits
                # it or the returned value cannot be safely correlated.
                accepted_observed = None
                try:
                    receipt_time = _observed_timestamp(response_payload.get("observed_finished_at"))
                    if receipt_time == _observed_timestamp(projected.get("observed_finished_at")):
                        accepted_observed = receipt_time.isoformat().replace("+00:00", "Z")
                except _ProjectionError:
                    pass
        except HTTPError as exc:
            return _publish_failed(
                stage="http_response",
                category="http_error",
                http_status=_numeric_http_status(exc.code),
                qrs_error_code=_safe_qrs_error_code(exc),
            )
        except TimeoutError:
            return _publish_failed(stage="request", category="timeout")
        except URLError:
            return _publish_failed(stage="request", category="url_error")
        except OSError:
            return _publish_failed(stage="request", category="transport_error")
        except Exception:
            return _publish_failed(stage="unknown", category="unknown")
        return {"status": "published", **({"observed_finished_at": accepted_observed} if accepted_observed else {})}
    except _ProjectionError as exc:
        return _projection_error_result(exc)


def _numeric_http_status(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599:
        return value
    return None


def _safe_qrs_error_code(error: HTTPError) -> str:
    try:
        body = error.read(_HTTP_ERROR_BODY_LIMIT + 1)
    except Exception:
        return "unknown"
    return _safe_qrs_error_code_from_body(body)


def _safe_qrs_error_code_from_body(body: object) -> str:
    if not isinstance(body, bytes) or len(body) > _HTTP_ERROR_BODY_LIMIT:
        return "unknown"
    try:
        payload = json.loads(body)
    except Exception:
        return "unknown"
    code = payload.get("error") if isinstance(payload, Mapping) else None
    return code if isinstance(code, str) and code in _QRS_ACCOUNT_FACTS_ERROR_CODES else "unknown"


def _publish_failed(
    *,
    stage: str,
    category: str,
    http_status: int | None = None,
    qrs_error_code: str = "unknown",
) -> dict[str, Any]:
    return {
        "status": "skipped",
        "reason": "publish_failed",
        "diagnostics": {
            "stage": stage,
            "category": category,
            "http_status": http_status,
            "qrs_error_code": qrs_error_code,
            "outcome": "unknown",
        },
    }


def _ingress_diagnostic_result(
    *,
    http_status: int | None,
    qrs_error_code: str,
    category: str = "http_error",
    stage: str = "http_response",
) -> dict[str, Any]:
    verified = http_status == 400 and qrs_error_code == _INGRESS_DIAGNOSTIC_ERROR
    return {
        "status": "verified" if verified else "skipped",
        "reason": (
            "ingress_authentication_and_schema_rejection_verified"
            if verified
            else "ingress_diagnostic_unverified"
        ),
        "diagnostics": {
            "stage": stage,
            "category": category,
            "http_status": http_status,
            "qrs_error_code": qrs_error_code,
            "outcome": "rejected_before_storage" if verified else "unknown",
        },
    }


def diagnose_account_facts_ingress(*, sync_token: str) -> dict[str, Any]:
    """Send one fixed empty schema probe to verify protected QRS ingress only."""
    if not _text(sync_token):
        return {"status": "skipped", "reason": "publish_auth_unavailable"}
    request = Request(
        IBKR_ACCOUNT_FACTS_SYNC_URL,
        data=_INGRESS_DIAGNOSTIC_BODY,
        headers={
            "Authorization": f"Bearer {_text(sync_token)}",
            "Content-Type": "application/json",
            "User-Agent": IBKR_ACCOUNT_FACTS_USER_AGENT,
        },
        method="POST",
    )
    try:
        opener = build_opener(_NoRedirect())
        with opener.open(request, timeout=15) as response:
            status = _numeric_http_status(getattr(response, "status", None))
            if status != 400:
                return _ingress_diagnostic_result(
                    http_status=status,
                    qrs_error_code="unknown",
                    category="http_status",
                )
            try:
                body = response.read(_HTTP_ERROR_BODY_LIMIT + 1)
            except Exception:
                body = None
            return _ingress_diagnostic_result(
                http_status=status,
                qrs_error_code=_safe_qrs_error_code_from_body(body),
                category="http_status",
            )
    except HTTPError as exc:
        status = _numeric_http_status(exc.code)
        code = _safe_qrs_error_code(exc)
        return _ingress_diagnostic_result(http_status=status, qrs_error_code=code)
    except TimeoutError:
        return _ingress_diagnostic_result(
            http_status=None,
            qrs_error_code="unknown",
            category="timeout",
            stage="request",
        )
    except URLError:
        return _ingress_diagnostic_result(
            http_status=None,
            qrs_error_code="unknown",
            category="url_error",
            stage="request",
        )
    except OSError:
        return _ingress_diagnostic_result(
            http_status=None,
            qrs_error_code="unknown",
            category="transport_error",
            stage="request",
        )
    except Exception:
        return _ingress_diagnostic_result(
            http_status=None,
            qrs_error_code="unknown",
            category="unknown",
            stage="unknown",
        )


def _format_cli_result(result: Mapping[str, Any]) -> str:
    status = result.get("status") if result.get("status") in {"published", "unchanged", "verified", "skipped"} else "skipped"
    reason = result.get("reason") if isinstance(result.get("reason"), str) else "unknown"
    diagnostic = result.get("diagnostics")
    if not isinstance(diagnostic, Mapping):
        return f"{status}:{reason}"
    stage = (
        diagnostic.get("stage")
        if diagnostic.get("stage") in {"http_response", "request", "unknown"}
        else "unknown"
    )
    category = (
        diagnostic.get("category")
        if diagnostic.get("category") in {
            "http_status", "http_error", "response_invalid", "timeout", "url_error", "transport_error", "unknown"
        }
        else "unknown"
    )
    http_status = _numeric_http_status(diagnostic.get("http_status"))
    qrs_error_code = diagnostic.get("qrs_error_code")
    if not isinstance(qrs_error_code, str) or qrs_error_code not in _QRS_ACCOUNT_FACTS_ERROR_CODES:
        qrs_error_code = "unknown"
    outcome = diagnostic.get("outcome")
    if outcome not in {"rejected_before_storage", "unknown"}:
        outcome = "unknown"
    return (
        f"{status}:{reason}:stage={stage}:category={category}"
        f":http_status={http_status if http_status is not None else 'none'}"
        f":qrs_error_code={qrs_error_code}:outcome={outcome}"
    )


def _format_identity_mismatch_diagnostic(result: Mapping[str, Any]) -> str | None:
    if result.get("status") != "skipped" or result.get("reason") != "runtime_target_mismatch":
        return None
    return json.dumps(
        {
            "reason": "runtime_target_mismatch",
            "mismatched_fields": _safe_mismatched_fields(result.get("mismatched_fields")),
        },
        sort_keys=True,
    )


def _print_cli_result(result: Mapping[str, Any]) -> None:
    print(_format_cli_result(result))
    if result.get("status") == "published" and result.get("observed_finished_at"):
        try:
            timestamp = _observed_timestamp(result["observed_finished_at"]).isoformat().replace("+00:00", "Z")
        except _ProjectionError:
            pass
        else:
            print(json.dumps({"published_observed_finished_at": timestamp}, sort_keys=True))
    diagnostic = _format_identity_mismatch_diagnostic(result)
    if diagnostic is not None:
        print(diagnostic)
    if result.get("status") == "skipped" and result.get("reason") == "observation_stale":
        age = result.get("age_seconds")
        direction = result.get("direction")
        if type(age) is float and math.isfinite(age) and (
            (direction == "too_old" and age > IBKR_ACCOUNT_FACTS_MAX_AGE.total_seconds())
            or (direction == "future" and age < -timedelta(minutes=5).total_seconds())
        ):
            print(json.dumps({
                "reason": "observation_stale", "age_seconds": age, "direction": direction,
            }, sort_keys=True))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request: Request, *_args: object, **_kwargs: object) -> None:
        return None


def _report_candidate_uris(*, prefix: str, project_id: str, now: datetime) -> list[str]:
    """Two bounded monthly metadata listings; never silently truncate history."""
    current = now.astimezone(timezone.utc)
    months = (current.strftime("%Y-%m"), (current.replace(day=1) - timedelta(days=1)).strftime("%Y-%m"))
    candidates: list[tuple[datetime, str]] = []
    for month in months:
        month_prefix = f"{prefix.rstrip('/')}/{month}/"
        result = subprocess.run(
            # Keep the proven versionless gs:// listing. objects list --uri
            # returns REST self-links, not storage URLs accepted by provenance.
            ("gcloud", "storage", "ls", month_prefix, "--project", project_id),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if result.returncode != 0:
            # Empty month listings are ordinary; other listing failures fail closed.
            if "matched no objects" not in result.stderr.lower() and "not found" not in result.stderr.lower():
                raise _ProjectionError("report_listing_failed")
            continue
        if len(result.stdout) > 1024 * 1024 or len(result.stdout.splitlines()) > _REPORT_LIST_LIMIT:
            raise _ProjectionError("report_listing_failed")
        for uri in result.stdout.splitlines():
            normalized_uri = uri.strip()
            filename = PurePosixPath(urlsplit(normalized_uri).path).name
            if not normalized_uri.startswith(month_prefix) or not _REPORT_RUN_ID.fullmatch(filename):
                continue
            try:
                timestamp = datetime.strptime(filename[:-5], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            candidates.append((timestamp, normalized_uri))
    if not candidates:
        raise _ProjectionError("report_unavailable")
    return [uri for _, uri in sorted(set(candidates), reverse=True)]


def _latest_report_uri(*, prefix: str, project_id: str, now: datetime) -> str:
    return _report_candidate_uris(prefix=prefix, project_id=project_id, now=now)[0]


def _named_report_uri(*, prefix: str, report_name: str, now: datetime) -> str:
    """Resolve one strictly named report beneath the protected prefix."""
    if not isinstance(report_name, str) or _REPORT_RUN_ID.fullmatch(report_name) is None:
        raise _ProjectionError("report_name_invalid")
    try:
        report_time = datetime.strptime(report_name[:-5], "%Y%m%dT%H%M%SZ").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        raise _ProjectionError("report_name_invalid") from None
    if report_time.strftime("%Y%m%dT%H%M%SZ.json") != report_name:
        raise _ProjectionError("report_name_invalid")
    if report_time > now.astimezone(timezone.utc):
        raise _ProjectionError("report_name_future")
    return f"{prefix.rstrip('/')}/{report_time:%Y-%m}/{report_name}"


def _report_json_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise _ProjectionError("runtime_report_invalid")
        result[key] = value
    return result


def _report_json_constant(_value):
    raise _ProjectionError("runtime_report_invalid")


def _load_gcs_report(uri: str, *, project_id: str) -> dict[str, Any]:
    result = subprocess.run(
        ("gcloud", "storage", "cat", uri, "--project", project_id),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if result.returncode != 0:
        raise _ProjectionError("report_read_failed")
    if len(result.stdout.encode("utf-8")) > _REPORT_MAX_BYTES:
        raise _ProjectionError("runtime_report_invalid")
    try:
        value = json.loads(result.stdout, object_pairs_hook=_report_json_pairs, parse_constant=_report_json_constant)
    except (json.JSONDecodeError, TypeError):
        raise _ProjectionError("runtime_report_invalid") from None
    if not isinstance(value, dict):
        raise _ProjectionError("runtime_report_invalid")
    return value


def _normal_market_closed_without_snapshot(
    report, *, uri, expected, now, stable_binding: bool = False, allow_unpinned_revision: bool = False
) -> bool:
    """Only this proved normal skip may stop overshadowing a real snapshot."""
    if not isinstance(report, Mapping) or report.get("status") != "skipped":
        return False
    diagnostics = report.get("diagnostics")
    if (not isinstance(diagnostics, Mapping) or diagnostics.get("skip_reason") != "market_closed"
            or diagnostics.get("failure_category") not in (None, "") or report.get("errors") not in (None, [])):
        return False
    if "summary" in report and (not isinstance(report["summary"], Mapping) or "account_facts" in report["summary"]):
        return False
    try:
        filename = PurePosixPath(urlsplit(uri).path).name
        if _named_report_uri(prefix=expected["expected_report_prefix"], report_name=filename, now=now) != uri:
            return False
        started, finished = _observed_timestamp(report.get("started_at")), _observed_timestamp(report.get("finished_at"))
        if finished < started or finished > now.astimezone(timezone.utc) + timedelta(minutes=5):
            return False
        # The original pure projector verifies the complete envelope, protected
        # account scope, revision and receipt *before* testing for account_facts.
        # With the key proved absent, this exact failure proves those guards held.
        _project_ibkr_account_facts_history(
            report,
            source_report_uri=uri,
            stable_binding=stable_binding,
            allow_unpinned_revision=allow_unpinned_revision,
            **expected,
        )
    except _ProjectionError as error:
        return error.reason == "account_facts_invalid"
    return False


def select_account_facts_report(
    *, expected, now, activity, report_name="", stable_binding: bool = False, allow_unpinned_revision: bool = False
):
    """Read at most 64 reports; new errors and exact names never fall back."""
    prefix, project = expected["expected_report_prefix"], expected["expected_project_id"]
    if report_name:
        uri = _named_report_uri(prefix=prefix, report_name=report_name, now=now)
        return uri, _load_gcs_report(uri, project_id=project)
    uri = _latest_report_uri(prefix=prefix, project_id=project, now=now)
    report = _load_gcs_report(uri, project_id=project)
    if not _normal_market_closed_without_snapshot(
        report, uri=uri, expected=expected, now=now,
        stable_binding=stable_binding, allow_unpinned_revision=allow_unpinned_revision,
    ):
        return uri, report
    activity.update(latest_run_status="skipped", latest_run_stop_reason="market_closed", skipped_market_closed_reports=1)
    candidates = _report_candidate_uris(prefix=prefix, project_id=project, now=now)
    # Do not hide a new report that arrived between the two bounded listings.
    if not candidates or candidates[0] != uri:
        raise _ProjectionError("report_selection_changed")
    for uri in candidates[1:_REPORT_READ_LIMIT]:
        report = _load_gcs_report(uri, project_id=project)
        if not _normal_market_closed_without_snapshot(
            report, uri=uri, expected=expected, now=now,
            stable_binding=stable_binding, allow_unpinned_revision=allow_unpinned_revision,
        ):
            return uri, report
        activity["skipped_market_closed_reports"] += 1
    raise _ProjectionError("report_unavailable")


def _serving_runtime_revision(expected: Mapping[str, Any]) -> str:
    from scripts.account_facts_serving_revision import ServingRevisionError, resolve

    try:
        return resolve(expected, os.environ)
    except ServingRevisionError as error:
        raise _ProjectionError(str(error)) from None
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        raise _ProjectionError("serving_revision_metadata_invalid") from None


def main() -> int:
    """Workflow-only, explicitly enabled single-report publisher."""
    activity = {}
    try:
        target = _text(os.environ.get("IBKR_ACCOUNT_FACTS_TARGET"))
        if target == IBKR_ACCOUNT_FACTS_INGRESS_DIAGNOSTIC_TARGET:
            result = diagnose_account_facts_ingress(
                sync_token=os.environ.get(IBKR_ACCOUNT_FACTS_SYNC_TOKEN_ENV, "")
            )
            _print_cli_result(result)
            return 0 if result.get("status") == "verified" else 1
        if target in IBKR_ACCOUNT_FACTS_ADDITIONAL_TARGETS:
            os.environ.update(additional_target_environment(target))
        elif target != IBKR_ACCOUNT_FACTS_PRIMARY_TARGET:
            print("skipped:target_disabled")
            return 0
        prefix = _required_private_setting("IBKR_ACCOUNT_FACTS_REPORT_PREFIX")
        expected_prefix = prefix
        stable_binding = _stable_binding_enabled()
        resolve_serving = os.environ.get("IBKR_ACCOUNT_FACTS_RESOLVE_SERVING_REVISION") == "true"
        allow_unpinned = stable_binding and _allow_unpinned_revision()
        expected = {
            "target_id": _required_private_setting("IBKR_ACCOUNT_FACTS_TARGET_ID"),
            "expected_report_prefix": expected_prefix,
            "expected_project_id": _required_private_setting("IBKR_ACCOUNT_FACTS_PROJECT_ID"),
            "expected_service_name": _required_private_setting("IBKR_ACCOUNT_FACTS_SERVICE_NAME"),
            "expected_runtime_revision": (
                _text(os.environ.get("IBKR_ACCOUNT_FACTS_RUNTIME_REVISION"))
                if allow_unpinned or (stable_binding and resolve_serving)
                else _required_private_setting("IBKR_ACCOUNT_FACTS_RUNTIME_REVISION")
            ),
            "expected_account_scope": _required_private_setting("IBKR_ACCOUNT_FACTS_ACCOUNT_SCOPE"),
            "expected_account_selector": _expected_account_selector(),
            "expected_deployment_selector": _required_private_setting("IBKR_ACCOUNT_FACTS_DEPLOYMENT_SELECTOR"),
        }
        now = datetime.now(timezone.utc)
        report_name = os.environ.get("IBKR_ACCOUNT_FACTS_REPORT_NAME", "")
        if resolve_serving:
            if report_name:
                raise _ProjectionError("serving_revision_named_report_forbidden")
            resolved_serving = _exact_text(_serving_runtime_revision(expected))
            if not resolved_serving:
                raise _ProjectionError("serving_revision_unavailable")
            expected["expected_runtime_revision"] = resolved_serving
        uri, report = select_account_facts_report(
            expected=expected,
            now=now,
            activity=activity,
            report_name=report_name,
            stable_binding=stable_binding,
            allow_unpinned_revision=allow_unpinned,
        )
        if resolve_serving:
            rechecked_serving = _exact_text(_serving_runtime_revision(expected))
            if not rechecked_serving or rechecked_serving != expected["expected_runtime_revision"]:
                raise _ProjectionError("serving_revision_changed")
        result = publish_ibkr_account_facts_history(
            report,
            now=now,
            source_report_uri=uri,
            sync_url=os.environ.get("IBKR_ACCOUNT_FACTS_SYNC_URL", ""),
            sync_token=os.environ.get(IBKR_ACCOUNT_FACTS_SYNC_TOKEN_ENV, ""),
            include_positions=os.environ.get("IBKR_ACCOUNT_FACTS_INCLUDE_POSITIONS", "").strip().lower() == "true",
            stable_binding=stable_binding,
            allow_unpinned_revision=allow_unpinned,
            **expected,
        )
        _print_cli_result(result)
        return 0 if result["status"] in {"published", "unchanged"} else 1
    except _ProjectionError as exc:
        _print_cli_result(_projection_error_result(exc))
        return 1
    except Exception:
        print("skipped:publisher_error")
        return 1
    finally:
        if activity:
            print(json.dumps({"report_selection": activity}, sort_keys=True))


def _validate_report_account_identity(report: Mapping[str, Any], **expected: Any):
    """Validate report deployment and single-account identity without projecting balances."""
    stable_binding = expected.get("stable_binding") is True
    allow_unpinned = stable_binding and expected.get("allow_unpinned_revision") is True
    expected_fields = {
        "project_id": _text(expected["expected_project_id"]),
        "service_name": _text(expected["expected_service_name"]),
        "runtime_revision": _text(expected["expected_runtime_revision"]),
        "account_scope": _text(expected["expected_account_scope"]),
        "deployment_selector": _text(expected["expected_deployment_selector"]),
    }
    required_expected = {
        field: value for field, value in expected_fields.items()
        if field != "runtime_revision" or not allow_unpinned
    }
    if any(not value for value in required_expected.values()):
        raise _ProjectionError("expected_target_invalid")
    expected_selector = _selector(expected["expected_account_selector"])
    if len(expected_selector) != 1 or expected_selector[0].lower() == "default":
        raise _ProjectionError("expected_target_invalid")

    target = report.get("runtime_target")
    diagnostics = report.get("diagnostics")
    receipt = report.get("runtime_release_receipt")
    if (
        report.get("schema_version") != RUNTIME_REPORT_SCHEMA
        or report.get("platform") != "interactive_brokers"
        or report.get("deploy_target") != "cloud_run"
        or not isinstance(target, Mapping)
        or not isinstance(diagnostics, Mapping)
        or (receipt is not None and not isinstance(receipt, Mapping))
    ):
        raise _ProjectionError("runtime_report_invalid")
    actual_fields = {
        "project_id": _exact_text(report.get("project_id")),
        "service_name": _exact_text(report.get("service_name")),
        "runtime_revision": _exact_text(diagnostics.get("runtime_revision")),
        "account_scope": _exact_text(report.get("account_scope")),
        "deployment_selector": _exact_text(target.get("deployment_selector")),
    }
    actual_selector = _selector(target.get("account_selector"))
    unpinned_stable = allow_unpinned and not expected_fields["runtime_revision"]
    mismatched_fields = [
        field for field in actual_fields
        if (field != "runtime_revision" or not unpinned_stable)
        and actual_fields[field] != expected_fields[field]
    ]
    if unpinned_stable and not _is_service_runtime_revision(
        actual_fields["runtime_revision"], expected_fields["service_name"]
    ):
        mismatched_fields.append("runtime_revision")
    if actual_selector != expected_selector:
        mismatched_fields.append("account_selector")
    if mismatched_fields:
        raise _ProjectionError("runtime_target_mismatch", mismatched_fields=mismatched_fields)
    if unpinned_stable:
        if isinstance(receipt, Mapping) and "runtime_revision" in receipt:
            raw_receipt_rev = receipt.get("runtime_revision")
            if not isinstance(raw_receipt_rev, str) or raw_receipt_rev != actual_fields["runtime_revision"]:
                raise _ProjectionError(
                    "runtime_target_mismatch", mismatched_fields=["runtime_release_receipt.runtime_revision"]
                )
    else:
        receipt_revision = _text(receipt.get("runtime_revision")) if isinstance(receipt, Mapping) else ""
        if receipt_revision and receipt_revision != actual_fields["runtime_revision"]:
            raise _ProjectionError(
                "runtime_target_mismatch", mismatched_fields=["runtime_release_receipt.runtime_revision"]
            )

    summary = report.get("summary")
    facts = summary.get("account_facts") if isinstance(summary, Mapping) else None
    if not isinstance(facts, Mapping) or facts.get("schema_version") != SNAPSHOT_SCHEMA:
        raise _ProjectionError("account_facts_invalid")
    account_ids = _selector(facts.get("account_ids"))
    if (
        len(account_ids) != 1
        or account_ids != expected_selector
        or _ACCOUNT_ID.fullmatch(account_ids[0]) is None
    ):
        raise _ProjectionError("account_identity_mismatch")
    return actual_fields, actual_selector, facts


def _project_ibkr_account_facts_history(
    report: Mapping[str, Any],
    **expected: Any,
) -> dict[str, Any]:
    if not isinstance(report, Mapping):
        raise _ProjectionError("runtime_report_invalid")
    target_id = _text(expected["target_id"])
    if not target_id or _TARGET_ID.fullmatch(target_id) is None:
        raise _ProjectionError("expected_target_invalid")
    source_report_uri = _source_report_uri(
        _text(expected["source_report_uri"]), _text(expected["expected_report_prefix"])
    )
    actual_fields, actual_selector, facts = _validate_report_account_identity(report, **expected)
    if facts.get("currency") != "USD":
        raise _ProjectionError("account_facts_invalid")

    started = _observed_timestamp(report.get("started_at"))
    finished = _observed_timestamp(report.get("finished_at"))
    if finished < started:
        raise _ProjectionError("observation_invalid")
    observed = _observed_timestamp(facts.get("observed_at"))
    if observed < started or observed > finished:
        raise _ProjectionError("observation_invalid")

    net_assets = _decimal_text(facts.get("net_assets"), nullable=True)
    cash = _project_cash(facts.get("cash"))
    stable_binding = expected.get("stable_binding") is True
    if stable_binding:
        binding_id = _stable_bound_source_id(
            project_id=actual_fields["project_id"],
            service_name=actual_fields["service_name"],
            account_scope=actual_fields["account_scope"],
            account_selector=actual_selector,
            deployment_selector=actual_fields["deployment_selector"],
        )
    else:
        binding_id = _bound_source_id(
            project_id=actual_fields["project_id"],
            service_name=actual_fields["service_name"],
            runtime_revision=actual_fields["runtime_revision"],
            account_scope=actual_fields["account_scope"],
            account_selector=actual_selector,
            deployment_selector=actual_fields["deployment_selector"],
        )
    body: dict[str, Any] = {
        "schema_version": HISTORY_SCHEMA,
        "snapshot_schema_version": SNAPSHOT_SCHEMA,
        "account_scope": actual_fields["account_scope"],
        "target_id": target_id,
        "source_binding": {
            "kind": SOURCE_BINDING_KIND,
            "status": "bound",
            "id": binding_id,
        },
        "observed_started_at": observed.isoformat(),
        "observed_finished_at": observed.isoformat(),
        "snapshot_atomic": False,
        "observation_date": observed.date().isoformat(),
        "broker_reported_balances": [{"currency": "USD", "net_assets": net_assets}],
        "cash": cash,
        "account_ids": [actual_selector[0]],
    }
    positions = _project_positions(facts)
    if positions is not None:
        body["broker_reported_positions"] = positions
        body["broker_reported_positions_scope"] = POSITIONS_SCOPE
        if facts.get("broker_reported_positions_complete") is True:
            body["broker_reported_positions_complete"] = True
    return body


__all__ = [
    "diagnose_account_facts_ingress",
    "project_ibkr_account_facts_history",
    "publish_ibkr_account_facts_history",
]


if __name__ == "__main__":
    raise SystemExit(main())
