"""Thin broker adapter delegating Console runtime-control checks to QuantPlatformKit."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from quant_platform_kit.common.runtime_control_client import (
    CONTROL_ACCOUNT_ENV,
    CONTROL_ENDPOINT_ENV,
    CONTROL_TOKEN_ENV,
    DEFAULT_TIMEOUT_SECONDS,
    EXPECTED_SCHEMA,
    RuntimeControlDecision,
    USER_AGENT,
    _NoRedirect,
    _fail_closed,
    _valid_endpoint,
    apply_runtime_control_gate as _qpk_apply_runtime_control_gate,
    fetch_runtime_control_config,
    is_control_plane_paused_report,
)


def apply_runtime_control_gate(
    dry_run_only_override: bool | None,
    *,
    platform: str,
    account: str,
    env: Mapping[str, str] | None = None,
    fetcher: Any = None,
) -> tuple[bool | None, RuntimeControlDecision | None]:
    """Clamp live/default cycles to dry-run when Console control plane disables trading."""
    return _qpk_apply_runtime_control_gate(
        dry_run_only_override,
        platform=platform,
        account=account,
        env=env,
        fetcher=fetch_runtime_control_config if fetcher is None else fetcher,
    )


def is_explicit_control_plane_pause(decision: RuntimeControlDecision | None) -> bool:
    """Return True only when Console explicitly confirmed account is paused."""
    return (
        isinstance(decision, RuntimeControlDecision)
        and decision.configured is True
        and decision.ok is True
        and decision.found is True
        and decision.trading_enabled is False
        and str(decision.observation_role or "").strip().lower() == "paused"
        and str(decision.reason or "").strip() == "control_plane_paused"
    )


__all__ = [
    "CONTROL_ACCOUNT_ENV",
    "CONTROL_ENDPOINT_ENV",
    "CONTROL_TOKEN_ENV",
    "DEFAULT_TIMEOUT_SECONDS",
    "EXPECTED_SCHEMA",
    "RuntimeControlDecision",
    "USER_AGENT",
    "_NoRedirect",
    "_fail_closed",
    "_valid_endpoint",
    "apply_runtime_control_gate",
    "fetch_runtime_control_config",
    "is_control_plane_paused_report",
    "is_explicit_control_plane_pause",
]
