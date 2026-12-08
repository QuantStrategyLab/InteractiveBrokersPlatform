"""Fail-closed client for Console ``GET /api/internal/runtime-control-config``."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

CONTROL_ENDPOINT_ENV = "RUNTIME_CONTROL_CONFIG_ENDPOINT"
CONTROL_TOKEN_ENV = "RUNTIME_CONTROL_CONFIG_READ_TOKEN"
CONTROL_ACCOUNT_ENV = "RUNTIME_CONTROL_ACCOUNT_KEY"
EXPECTED_SCHEMA = "qsl.runtime_control_config.v1"
DEFAULT_TIMEOUT_SECONDS = 5.0
USER_AGENT = "QSL-Runtime-Control/1.0"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(req.full_url, code, "redirect_refused", headers, fp)


@dataclass(frozen=True)
class RuntimeControlDecision:
    configured: bool
    ok: bool
    found: bool
    observation_role: str
    execution_mode: str
    strategy_profile: str | None
    trading_enabled: bool
    risk_tier: str | None
    revision: int | None
    reason: str

    def to_diagnostics(self) -> dict[str, Any]:
        return {
            "configured": self.configured,
            "ok": self.ok,
            "found": self.found,
            "observation_role": self.observation_role,
            "execution_mode": self.execution_mode,
            "strategy_profile": self.strategy_profile,
            "trading_enabled": self.trading_enabled,
            "risk_tier": self.risk_tier,
            "revision": self.revision,
            "reason": self.reason,
        }


def _fail_closed(reason: str, *, found: bool = False, role: str = "paused",
                 mode: str = "paused", profile: str | None = None,
                 risk_tier: str | None = None, revision: int | None = None) -> RuntimeControlDecision:
    return RuntimeControlDecision(
        configured=True,
        ok=False,
        found=found,
        observation_role=role,
        execution_mode=mode,
        strategy_profile=profile,
        trading_enabled=False,
        risk_tier=risk_tier,
        revision=revision,
        reason=reason,
    )


def _valid_endpoint(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    if parsed.scheme == "https" and bool(parsed.netloc):
        return True
    if parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}:
        return True
    return False


def fetch_runtime_control_config(
    *,
    platform: str,
    account: str,
    env: Mapping[str, str] | None = None,
    opener: Any = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> RuntimeControlDecision:
    """Query Console control-plane config for one broker account.

    When ``RUNTIME_CONTROL_CONFIG_ENDPOINT`` is unset, returns
    ``configured=False`` so legacy callers preserve existing behavior.
    When configured, any error, missing token, redirect, unknown account, or
    non-active role fails closed with ``trading_enabled=False``.
    """
    source = os.environ if env is None else env
    endpoint = str(source.get(CONTROL_ENDPOINT_ENV, "") or "").strip()
    if not endpoint:
        return RuntimeControlDecision(
            configured=False,
            ok=True,
            found=False,
            observation_role="unconfigured",
            execution_mode="unconfigured",
            strategy_profile=None,
            trading_enabled=True,
            risk_tier=None,
            revision=None,
            reason="control_plane_not_configured",
        )

    if not _valid_endpoint(endpoint):
        return _fail_closed("invalid_control_endpoint")

    token = str(source.get(CONTROL_TOKEN_ENV, "") or "").strip()
    if not token:
        return _fail_closed("missing_control_token")

    account_key = str(source.get(CONTROL_ACCOUNT_ENV, "") or account or "").strip()
    if not account_key:
        return _fail_closed("missing_account_key")

    query = urllib.parse.urlencode({"platform": platform.strip().lower(), "account": account_key})
    separator = "&" if "?" in endpoint else "?"
    full_url = f"{endpoint}{separator}{query}"
    req = urllib.request.Request(
        full_url,
        method="GET",
        headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
    )
    http_opener = opener if opener is not None else urllib.request.build_opener(_NoRedirect())
    try:
        with http_opener.open(req, timeout=max(1.0, min(float(timeout_seconds), 15.0))) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read(65536)
    except urllib.error.HTTPError as exc:
        code = exc.code
        try:
            exc.close()
        except Exception:
            pass
        return _fail_closed(f"control_http_{code}")
    except Exception:
        return _fail_closed("control_plane_unreachable")

    if status != 200:
        return _fail_closed(f"control_http_{status}")

    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        return _fail_closed("invalid_control_json")

    if (
        not isinstance(payload, dict)
        or payload.get("ok") is not True
        or payload.get("schema_version") != EXPECTED_SCHEMA
        or not isinstance(payload.get("control"), dict)
    ):
        return _fail_closed("invalid_control_payload")

    ctrl = payload["control"]
    found = ctrl.get("found") is True
    role = str(ctrl.get("observation_role") or "paused").strip().lower()
    mode = str(ctrl.get("execution_mode") or "paused").strip().lower()
    profile = str(ctrl.get("strategy_profile") or "").strip() or None
    risk_tier = str(ctrl.get("risk_tier") or "").strip().upper() or None
    revision = ctrl.get("revision") if type(ctrl.get("revision")) is int else None
    trading_enabled = bool(
        found
        and ctrl.get("trading_enabled") is True
        and role == "active"
        and profile is not None
        and profile.lower() != "snapshot_only"
        and mode == "live"
    )
    if not found:
        reason = "account_not_found_in_control_plane"
    elif trading_enabled:
        reason = "control_plane_active"
    else:
        reason = f"control_plane_{role}"

    return RuntimeControlDecision(
        configured=True,
        ok=True,
        found=found,
        observation_role=role,
        execution_mode=mode,
        strategy_profile=profile,
        trading_enabled=trading_enabled,
        risk_tier=risk_tier,
        revision=revision,
        reason=reason,
    )


def apply_runtime_control_gate(
    dry_run_only_override: bool | None,
    *,
    platform: str,
    account: str,
    fetcher: Any = None,
) -> tuple[bool | None, RuntimeControlDecision | None]:
    """Clamp live/default cycles to dry-run when Console control plane disables trading."""
    if dry_run_only_override is True:
        return True, None
    resolve = fetch_runtime_control_config if fetcher is None else fetcher
    decision = resolve(platform=platform, account=account)
    if decision.configured and not decision.trading_enabled:
        return True, decision
    return dry_run_only_override, decision
