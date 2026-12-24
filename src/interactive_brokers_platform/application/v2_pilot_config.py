"""Bind protected IB pilot approvals to the pinned deployment."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import re

from quant_platform_kit.risk.pilot_execution_limits import (
    PilotExecutionLimits,
    PilotLimitError,
    parse_pilot_execution_limits,
)
from quant_platform_kit.risk.pilot_live_cap import PilotCapBinding, parse_pilot_cap_record
from quant_platform_kit.risk.v2_policy import V2PolicySpec


# The feed reader combines tick-by-tick BidAsk with RTTradeVolume (375).
QUOTE_SOURCE = "feed"
DELAYED = "delayed"
DELAY_SECONDS = 900


def delayed_limits(limits: PilotExecutionLimits) -> bool:
    return (
        limits.allowed_quote_sources == {DELAYED}
        and limits.max_half_spread_bps == 10 and limits.max_clock_skew_seconds == 2
        and limits.max_quote_age_seconds == 1200 and limits.max_limit_deviation_bps == 125
    )


def _quote_limits(limits: PilotExecutionLimits) -> bool:
    return delayed_limits(limits) or (
        limits.allowed_quote_sources == {QUOTE_SOURCE}
        and limits.max_half_spread_bps == 10 and limits.max_clock_skew_seconds == 2
        and limits.max_quote_age_seconds == 10
    )


@dataclass(frozen=True)
class PilotRuntimeConfig:
    account_id: str
    limits: PilotExecutionLimits


def load_pilot_config(
    *,
    read_approved_document: Callable[[str], str],
    binding: PilotCapBinding,
    accounts_by_key: Mapping[str, str],
    ib_gateway_mode: str,
    target_id: str,
    risk_tier: str,
    approval_id: str,
    spec: V2PolicySpec,
    now: datetime,
) -> PilotRuntimeConfig:
    """The reader and account map must come from the protected release settings."""
    try:
        account = accounts_by_key[binding.account_key]
        document = read_approved_document("pilot-live-cap.v1")
        cap = parse_pilot_cap_record(document)
        if cap.valid_until - cap.signed_at > timedelta(days=90):
            raise PilotLimitError("PILOT_APPROVAL_INVALID")
        limits = parse_pilot_execution_limits(
            read_approved_document("pilot-execution-limits.v1"),
            binding=binding, cap_record=cap, spec=spec, now=now,
        )
    except (KeyError, TypeError, ValueError):
        raise PilotLimitError("PILOT_APPROVAL_INVALID") from None

    # The approved full spread is 20 bps. QPK stores the half spread.
    if (
        binding.broker != "ibkr" or not isinstance(account, str)
        # QPK validates the whole schedule but exposes only the active step.
        or cap.step != 1 or len(json.loads(document)["steps"]) != 1
        or ib_gateway_mode not in ("paper", "live")
        or not re.fullmatch(r"DU[A-Z]?[0-9]+" if ib_gateway_mode == "paper" else r"[UFI][0-9]+", account)
        or (limits.target_id, limits.risk_tier, limits.approval_id) != (target_id, risk_tier, approval_id)
        or not _quote_limits(limits)
    ):
        raise PilotLimitError("PILOT_APPROVAL_INVALID")
    return PilotRuntimeConfig(account, limits)
