"""Publish one protected IBKR daily projection once, with a dedicated identity."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

from scripts import diagnose_account_facts_identity as identity
from scripts import project_ibkr_runtime_daily as daily
from scripts import publish_account_facts_from_report as publisher
from scripts.console_config import console_base_url


def _source_binding_id(expected):
    """Revision-independent id when the stable-binding flag is on, else the legacy revision-bound id."""
    stable = publisher._stable_binding_enabled()
    fields = ["project_id", "service_name", "account_scope", "account_selector", "deployment_selector"]
    if not stable:
        fields.insert(2, "runtime_revision")
    build = publisher._stable_bound_source_id if stable else publisher._bound_source_id
    return build(**{name: expected["expected_" + name] for name in fields})


def publish_once(*, expected, target_key, account_key, business_date, observed_at, token, origin):
    if not all(isinstance(v, str) and v and not any(c.isspace() for c in v)
               for v in (target_key, account_key, token, origin)):
        raise ValueError("daily_config_invalid")
    endpoint = urlsplit(origin)
    if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username is not None
            or endpoint.password is not None or endpoint.path or endpoint.query or endpoint.fragment):
        raise ValueError("daily_config_invalid")
    # Validate target and day before accessing the archive.
    daily.project_ibkr_runtime_daily([], expected=expected, target_key=target_key,
                                     business_date=business_date, observed_at=observed_at)
    source_id = _source_binding_id(expected)
    projection = daily.project_ibkr_runtime_daily_from_archive(expected=expected, target_key=target_key,
                                                                business_date=business_date, observed_at=observed_at)
    payload = json.dumps(projection, ensure_ascii=True, separators=(",", ":")).encode()
    request = Request(origin + "/api/runtime-daily/sync", data=payload, method="POST", headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json",
        "X-QSL-Source-Binding-ID": source_id, "User-Agent": publisher.IBKR_ACCOUNT_FACTS_USER_AGENT,
    })
    expected_ack = {"ok": True, "stored": True, "platform": "ibkr", "account_key": account_key,
                    "target_key": target_key, "business_date": business_date, "observed_at": projection["observed_at"]}
    failure = _post_and_check(request, expected_ack)
    if failure is not None:
        return failure
    return {"status": "published", "observed_at": projection["observed_at"], "completeness": "incomplete"}


def _post_and_check(request, expected_ack):
    """Send once; return None on a matching ACK, else an unconfirmed result."""
    stage = "send"
    try:
        with build_opener(publisher._NoRedirect()).open(request, timeout=20) as response:
            stage = "response"
            raw = response.read(publisher._HTTP_ERROR_BODY_LIMIT + 1)
            if not 200 <= response.status < 300 or len(raw) > publisher._HTTP_ERROR_BODY_LIMIT:
                raise ValueError
            ack = json.loads(raw)
        stage = "ack"
        if not isinstance(ack, dict) or any(type(ack.get(k)) is not type(v) or ack[k] != v for k, v in expected_ack.items()):
            raise ValueError
    except HTTPError as exc:
        return _unconfirmed("http", exc.code, _error_code(exc))
    except Exception as exc:
        return _unconfirmed(stage, None, type(exc).__name__)
    return None


def _error_code(exc):
    # Only the receiver's short machine-readable error code is kept; nothing else from the body.
    try:
        body = json.loads(exc.read(publisher._HTTP_ERROR_BODY_LIMIT))
    except Exception:
        return "unreadable_body"
    code = body.get("error") if isinstance(body, dict) else None
    if not isinstance(code, str):
        return "no_error_code"
    return "".join(c if c.isalnum() or c in "_ -" else "_" for c in code)[:80]


def _unconfirmed(stage, http_status, detail):
    result = {"status": "unconfirmed", "reason": "daily_publish_outcome_unknown", "stage": stage, "detail": detail}
    if http_status is not None:
        result["http_status"] = http_status
    return result


def verify_receiver_token(*, token, origin):
    """Authenticate against the existing receiver without reaching storage."""
    if not isinstance(token, str) or not token or any(c.isspace() for c in token):
        return False
    endpoint = urlsplit(origin)
    if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username is not None
            or endpoint.password is not None or endpoint.path or endpoint.query or endpoint.fragment):
        return False
    request = Request(origin + "/api/runtime-daily/sync", data=b"{", method="POST", headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json",
        "User-Agent": publisher.IBKR_ACCOUNT_FACTS_USER_AGENT,
    })
    try:
        with build_opener(publisher._NoRedirect()).open(request, timeout=20):
            return False
    except HTTPError as response:
        try:
            body = response.read(1025)
            return response.code == 400 and len(body) <= 1024 and json.loads(body) == {
                "ok": False, "error": "request body must be valid JSON"}
        except (ValueError, OSError):
            return False
    except Exception:
        return False


def main(*, target_key=None, account_key=None):
    try:
        if not os.environ.get("QSL_CONSOLE_BASE_URL"):
            raise ValueError("daily_config_invalid")
        expected = identity.resolve_expected()
        now = datetime.now(timezone.utc)
        result = publish_once(expected=expected, target_key=target_key if target_key is not None else os.environ.get("IBKR_RUNTIME_DAILY_TARGET_KEY", ""),
                              account_key=account_key if account_key is not None else os.environ.get("IBKR_RUNTIME_DAILY_ACCOUNT_KEY", ""),
                              business_date=os.environ.get("IBKR_RUNTIME_DAILY_BUSINESS_DATE", ""), observed_at=now,
                              token=os.environ.get("IBKR_RUNTIME_DAILY_SYNC_TOKEN", ""), origin=console_base_url())
    except Exception:
        result = {"status": "failed", "reason": "daily_projection_or_config_failed"}
    print(json.dumps(result, separators=(",", ":")))
    return 0 if result["status"] == "published" else 1


if __name__ == "__main__":
    raise SystemExit(main())
