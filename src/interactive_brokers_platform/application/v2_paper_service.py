"""Isolated V2 ``BALANCED_COMPOUNDING`` ``PAPER`` planning and execution service.

The module wires the frozen V2-S0 policy, the V2 signal composer, the OD-12
capital-scaling engine, the flow-adjusted HWM, whole-share representability,
IBKR ``PRO_TIERED`` settled-cash-only sizing, the ``V7`` abnormal-spread collar
and the ``HB1`` pre-submit guard into one offline-testable paper cycle.

It is deliberately independent of the four legacy personal live services and of
``policy v0``.  Nothing here grants live authority: ``live``, ``pilot_live``,
``kelly``, ``stop_loss_return`` and ``H`` remain off, and the activation
switches default to dry-run so a service can be wired before it is enabled.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import math
from pathlib import Path
import re
import threading
from typing import Any
from urllib.parse import urlsplit

from quant_platform_kit.common.models import ExecutionReport, OrderIntent
from quant_platform_kit.common.ports import ExecutionPort
from quant_platform_kit.execution import (
    SessionGuardedExecutionPort,
    SessionGuardRejected,
)
from quant_platform_kit.risk import (
    CorporateActionSplit,
    ExecutionCostDriftConfig,
    ExecutionCostDriftReport,
    ExternalCashFlow,
    FillCostObservation,
    FlowAdjustedHwmState,
    FlowAdjustedHwmUpdate,
    NavCashFlowObservation,
    TwrCapitalLadderReport,
    V2PolicySpec,
    V2PolicySpecError,
    V2PortfolioTarget,
    V2SpecNotFrozenError,
    advance_flow_adjusted_hwm,
    broker_heartbeat,
    central_halt,
    compute_v2_bucket_a_target_weights,
    compute_v2_portfolio_target_weights,
    estimate_ibkr_commission_usd,
    evaluate_execution_cost_drift,
    evaluate_twr_and_capital_ladder,
    load_v2_policy,
)
from quant_platform_kit.risk.capital_scaling import (
    CapitalScalingDecision,
    CapitalScalingState,
    RiskAction,
    advance_capital_scaling,
    nav_s_from_mean,
    nav_s_from_net_deposits,
)

from interactive_brokers_platform.application.v2_pre_submit_guard import (
    PaperPositionSnapshot,
    V2PreSubmitBlocked,
    V2PreSubmitDecision,
    V2PreSubmitGuardConfig,
    V2PreSubmitGuardedExecutionPort,
    build_v2_guarded_execution_port,
)

_SERVICE_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
_PAPER_ACCOUNT_RE = re.compile(r"^DU[0-9]+$")
# Split so this source file contains no bare cloud URI literal.
_GCS_URI_PREFIX = "gs:" + "//"
_DRAFT_STATUS = "draft_pending_owner_freeze"
_FROZEN_STATUS = "frozen"

# Both spellings appear in legacy profile names; the service-name pattern only
# allows kebab-case, so matching both prevents a legacy profile from slipping
# through under a hyphenated alias.
_LEGACY_LIVE_IDENTIFIERS = (
    "soxl_soxx",
    "soxl-soxx",
    "tqqq",
    "global_etf_rotation",
    "global-etf-rotation",
    "russell_top50",
    "russell-top50",
    "live-demo01",
    "live-demo02",
    "live-demo03",
    "live-demo04",
)

_REQUIRED_FALSE_FLAGS: tuple[tuple[str, str], ...] = (
    ("live_enabled", "LIVE_MUST_REMAIN_OFF"),
    ("pilot_live_enabled", "PILOT_LIVE_MUST_REMAIN_OFF"),
    ("kelly_enabled", "KELLY_MUST_REMAIN_OFF"),
    ("stop_loss_return_enabled", "STOP_LOSS_RETURN_MUST_REMAIN_OFF"),
    ("margin_enabled", "MARGIN_MUST_BE_DISABLED"),
    ("options_enabled", "OPTIONS_MUST_BE_DISABLED"),
    ("futures_enabled", "FUTURES_MUST_BE_DISABLED"),
)

_DEFAULT_HEARTBEAT_SOURCES = ("ibkr_gateway", "market_data", "vps_probe")
_DEFAULT_MAX_HALF_SPREAD_BPS = 25.0
# Keep this aligned with IBKR ``_execution_account_state`` accepted statuses.
_ACCEPTED_ORDER_STATUSES = frozenset(
    {
        "filled",
        "partiallyfilled",
        "partial",
        "pendingsubmit",
        "apipending",
        "apipendingsubmit",
        "submitted",
        "presubmitted",
    }
)


def _is_finite_number(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def _is_positive_finite_number(value: object) -> bool:
    return _is_finite_number(value) and float(value) > 0.0


def _is_non_negative_finite_number(value: object) -> bool:
    return _is_finite_number(value) and float(value) >= 0.0


def _is_non_negative_int(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= 0


def _is_positive_timedelta(value: object) -> bool:
    return isinstance(value, timedelta) and value > timedelta(0)


def _is_non_negative_timedelta(value: object) -> bool:
    return isinstance(value, timedelta) and value >= timedelta(0)


def _is_zero_reserve(value: object) -> bool:
    return _is_finite_number(value) and float(value) == 0.0


def _valid_gcs_prefix(uri: object) -> bool:
    if not isinstance(uri, str) or not uri or uri != uri.strip():
        return False
    if not uri.startswith(_GCS_URI_PREFIX):
        return False
    if any(character in uri for character in ("\n", "\r", " ", "\t")):
        return False
    try:
        parsed = urlsplit(uri)
    except ValueError:
        return False
    return (
        parsed.scheme == "gs"
        and bool(parsed.netloc)
        and bool(parsed.path.strip("/"))
        and not parsed.query
        and not parsed.fragment
    )


def _legacy_live_identifier_in(service_name: str) -> bool:
    lowered = service_name.lower()
    return any(identifier in lowered for identifier in _LEGACY_LIVE_IDENTIFIERS)


def _service_name_errors(service_name: object) -> list[str]:
    if not isinstance(service_name, str):
        return ["INVALID_SERVICE_NAME"]
    errors: list[str] = []
    if not _SERVICE_NAME_RE.fullmatch(service_name):
        errors.append("INVALID_SERVICE_NAME")
    if "paper" not in service_name:
        errors.append("PAPER_SERVICE_NAME_MUST_CONTAIN_PAPER")
    if "live" in service_name:
        errors.append("PAPER_SERVICE_NAME_MUST_NOT_CONTAIN_LIVE")
    if _legacy_live_identifier_in(service_name):
        errors.append("LEGACY_LIVE_PROFILE_FORBIDDEN")
    return errors


def _valid_heartbeat_sources(value: object) -> bool:
    if not isinstance(value, tuple) or not value:
        return False
    seen: set[str] = set()
    for source in value:
        if not isinstance(source, str) or not source or source != source.strip():
            return False
        if source in seen:
            return False
        seen.add(source)
    return True


def _tuning_errors(config: V2PaperServiceConfig) -> list[str]:
    checks: tuple[tuple[bool, str], ...] = (
        (
            _valid_heartbeat_sources(config.required_heartbeat_sources),
            "INVALID_REQUIRED_HEARTBEAT_SOURCES",
        ),
        (_is_positive_timedelta(config.halt_max_age), "INVALID_HALT_MAX_AGE"),
        (_is_non_negative_timedelta(config.halt_clock_skew), "INVALID_HALT_CLOCK_SKEW"),
        (_is_positive_timedelta(config.heartbeat_max_age), "INVALID_HEARTBEAT_MAX_AGE"),
        (
            _is_positive_finite_number(config.heartbeat_max_latency_ms),
            "INVALID_HEARTBEAT_MAX_LATENCY_MS",
        ),
        (
            isinstance(config.allow_degraded_heartbeat, bool),
            "INVALID_ALLOW_DEGRADED_HEARTBEAT_FLAG",
        ),
        (
            _is_positive_timedelta(config.paper_positions_max_age),
            "INVALID_PAPER_POSITIONS_MAX_AGE",
        ),
    )
    return [code for ok, code in checks if not ok]


@dataclass(frozen=True)
class V2PaperServiceConfig:
    """Configuration for one isolated V2 ``BALANCED_COMPOUNDING`` paper service."""

    service_name: str
    account_id: str
    frozen_paper_nav_usd: float
    execution_mode: str = "paper"
    risk_tier: str = "BALANCED_COMPOUNDING"
    commission_schedule: str = "PRO_TIERED"
    whole_share_only: bool = True
    max_half_spread_bps: float = _DEFAULT_MAX_HALF_SPREAD_BPS
    dry_run_only: bool = True
    paper_enabled: bool = False
    allow_draft_spec_for_dry_run: bool = False
    live_enabled: bool = False
    pilot_live_enabled: bool = False
    kelly_enabled: bool = False
    stop_loss_return_enabled: bool = False
    external_reserve_h_usd: float = 0.0
    margin_enabled: bool = False
    options_enabled: bool = False
    futures_enabled: bool = False
    state_prefix: str | None = None
    required_heartbeat_sources: tuple[str, ...] = _DEFAULT_HEARTBEAT_SOURCES
    halt_max_age: timedelta = central_halt.DEFAULT_MAX_AGE
    halt_clock_skew: timedelta = central_halt.DEFAULT_CLOCK_SKEW
    heartbeat_max_age: timedelta = broker_heartbeat.DEFAULT_MAX_AGE
    heartbeat_max_latency_ms: float = broker_heartbeat.DEFAULT_MAX_LATENCY_MS
    allow_degraded_heartbeat: bool = False
    paper_positions_max_age: timedelta = broker_heartbeat.DEFAULT_MAX_AGE

    def to_pre_submit_guard_config(
        self,
        *,
        defensive_symbols: frozenset[str] = frozenset({"SHY"}),
    ) -> V2PreSubmitGuardConfig:
        """Return the matching HB1 guard configuration, or raise ``ValueError``."""

        errors = validate_v2_paper_service_config(self)
        if errors:
            raise ValueError("V2_PAPER_CONFIG_INVALID: " + ", ".join(errors))
        return V2PreSubmitGuardConfig(
            mode="paper",
            service_name=self.service_name,
            account_id=self.account_id,
            live_enabled=False,
            paper_enabled=self.paper_enabled and not self.dry_run_only,
            pilot_live_enabled=False,
            kelly_enabled=False,
            stop_loss_return_enabled=False,
            external_reserve_h_usd=0.0,
            margin_enabled=False,
            options_enabled=False,
            futures_enabled=False,
            required_heartbeat_sources=self.required_heartbeat_sources,
            halt_max_age=self.halt_max_age,
            halt_clock_skew=self.halt_clock_skew,
            heartbeat_max_age=self.heartbeat_max_age,
            heartbeat_max_latency_ms=self.heartbeat_max_latency_ms,
            allow_degraded_heartbeat=self.allow_degraded_heartbeat,
            defensive_symbols=frozenset(
                symbol.strip().upper() for symbol in defensive_symbols
            ),
            paper_positions_max_age=self.paper_positions_max_age,
        )


def validate_v2_paper_service_config(config: V2PaperServiceConfig) -> tuple[str, ...]:
    """Return every fail-closed violation for one paper service configuration."""

    if not isinstance(config, V2PaperServiceConfig):
        return ("INVALID_CONFIG",)

    errors: list[str] = []
    errors.extend(_service_name_errors(config.service_name))
    if not isinstance(config.account_id, str) or not _PAPER_ACCOUNT_RE.fullmatch(
        config.account_id
    ):
        errors.append("PAPER_ACCOUNT_MUST_BE_DU_SIMULATED")
    if not _is_positive_finite_number(config.frozen_paper_nav_usd):
        errors.append("INVALID_FROZEN_PAPER_NAV_USD")
    if config.execution_mode != "paper":
        errors.append("EXECUTION_MODE_MUST_BE_PAPER")
    if config.risk_tier != "BALANCED_COMPOUNDING":
        errors.append("RISK_TIER_MUST_BE_BALANCED_COMPOUNDING")
    if config.commission_schedule != "PRO_TIERED":
        errors.append("UNSUPPORTED_COMMISSION_SCHEDULE")
    if config.whole_share_only is not True:
        errors.append("WHOLE_SHARE_API_REQUIRED")
    if not _is_positive_finite_number(config.max_half_spread_bps):
        errors.append("INVALID_MAX_HALF_SPREAD_BPS")
    if not isinstance(config.dry_run_only, bool):
        errors.append("INVALID_DRY_RUN_ONLY_FLAG")
    if not isinstance(config.paper_enabled, bool):
        errors.append("INVALID_PAPER_ENABLED_FLAG")
    if config.paper_enabled is True and config.dry_run_only is True:
        errors.append("PAPER_ENABLED_REQUIRES_DRY_RUN_FALSE")
    if not isinstance(config.allow_draft_spec_for_dry_run, bool):
        errors.append("INVALID_ALLOW_DRAFT_SPEC_FOR_DRY_RUN_FLAG")
    if config.allow_draft_spec_for_dry_run is True and not (
        config.dry_run_only is True and config.paper_enabled is False
    ):
        errors.append("DRAFT_SPEC_ONLY_ALLOWED_IN_DRY_RUN")
    errors.extend(_activation_and_tuning_errors(config))
    return tuple(errors)


def _activation_and_tuning_errors(config: V2PaperServiceConfig) -> list[str]:
    errors = [
        code
        for attribute, code in _REQUIRED_FALSE_FLAGS
        if getattr(config, attribute) is not False
    ]
    if not _is_zero_reserve(config.external_reserve_h_usd):
        errors.append("EXTERNAL_RESERVE_H_MUST_BE_ZERO")
    if config.state_prefix is not None and not _valid_gcs_prefix(config.state_prefix):
        errors.append("INVALID_STATE_PREFIX_URI")
    errors.extend(_tuning_errors(config))
    return errors


@dataclass(frozen=True)
class V2QuoteSnapshot:
    """One bid/ask observation used by the ``V7`` abnormal-spread collar."""

    symbol: str
    bid_usd: float
    ask_usd: float


def _validate_required_symbols(required_symbols: object) -> tuple[str, ...] | None:
    if isinstance(required_symbols, (str, bytes, Mapping)):
        return None
    if not isinstance(required_symbols, Iterable):
        return None
    normalized: list[str] = []
    for raw in required_symbols:
        if not isinstance(raw, str) or not raw or not raw.strip():
            return None
        symbol = raw.strip().upper()
        if symbol not in normalized:
            normalized.append(symbol)
    if not normalized:
        return None
    return tuple(normalized)


def evaluate_v2_spread_collar(
    quotes: Mapping[str, V2QuoteSnapshot] | None,
    *,
    required_symbols: Iterable[str],
    max_half_spread_bps: float = _DEFAULT_MAX_HALF_SPREAD_BPS,
) -> tuple[bool, tuple[str, ...], dict[str, float]]:
    """Evaluate the ``V7`` fail-closed abnormal-spread collar.

    Returns ``(tripped, reasons, half_spreads_bps)``.  A missing, invalid,
    crossed, or wide quote trips the collar so new risk-increasing buys are
    blocked while risk-reducing sells remain permitted.
    """

    symbols = _validate_required_symbols(required_symbols)
    if symbols is None:
        return True, ("INVALID_REQUIRED_SYMBOLS",), {}

    reasons: list[str] = []
    half_spreads_bps: dict[str, float] = {}
    valid_limit = _is_positive_finite_number(max_half_spread_bps)
    if not valid_limit:
        reasons.append("INVALID_V7_SPREAD_COLLAR_BPS")

    if quotes is None:
        reasons.append("MISSING_V7_QUOTES")
        return True, tuple(reasons), half_spreads_bps
    if not isinstance(quotes, Mapping):
        reasons.append("INVALID_V7_QUOTES_MAPPING")
        return True, tuple(reasons), half_spreads_bps

    limit = float(max_half_spread_bps) if valid_limit else 0.0
    for symbol in symbols:
        snapshot = quotes.get(symbol)
        if not isinstance(snapshot, V2QuoteSnapshot) or snapshot.symbol != symbol:
            reasons.append(f"MISSING_QUOTE_{symbol}")
            continue
        if not (
            _is_positive_finite_number(snapshot.bid_usd)
            and _is_positive_finite_number(snapshot.ask_usd)
        ):
            reasons.append(f"INVALID_QUOTE_{symbol}")
            continue
        bid = float(snapshot.bid_usd)
        ask = float(snapshot.ask_usd)
        if ask < bid:
            reasons.append(f"CROSSED_QUOTE_{symbol}")
            continue
        mid = 0.5 * (bid + ask)
        half_bps = ((ask - bid) / (2.0 * mid)) * 10_000.0
        half_spreads_bps[symbol] = half_bps
        if valid_limit and half_bps > limit:
            reasons.append(f"V7_ABNORMAL_SPREAD_{symbol}")

    return bool(reasons), tuple(reasons), half_spreads_bps


def resolve_v2_paper_spec(
    spec: V2PolicySpec | None = None,
    *,
    spec_path: str | Path | None = None,
    allow_draft: bool = False,
) -> V2PolicySpec:
    """Load and validate the V2-S0 spec, enforcing the owner freeze gate."""

    resolved = load_v2_policy(spec_path) if spec is None else spec
    if not isinstance(resolved, V2PolicySpec):
        raise V2PolicySpecError("V2_SPEC_INVALID: expected V2PolicySpec")
    if not isinstance(resolved.spec, Mapping):
        raise V2PolicySpecError("V2_SPEC_INVALID: spec payload must be a mapping")
    if resolved.lambda_curve is None:
        raise V2PolicySpecError("V2_SPEC_INVALID: lambda_curve is required")
    try:
        resolved.capital_scaling_config("BALANCED_COMPOUNDING")
    except V2PolicySpecError as exc:
        raise V2PolicySpecError(
            "V2_SPEC_INVALID: BALANCED_COMPOUNDING scaling config is required"
        ) from exc
    if not isinstance(resolved.spec.get("capital_scaling"), Mapping):
        raise V2PolicySpecError("V2_SPEC_INVALID: capital_scaling is required")
    if not isinstance(resolved.spec.get("whole_share_representability"), Mapping):
        raise V2PolicySpecError(
            "V2_SPEC_INVALID: whole_share_representability is required"
        )

    if resolved.status == _FROZEN_STATUS:
        resolved.require_frozen()
        return resolved
    if allow_draft and resolved.status == _DRAFT_STATUS:
        return resolved
    raise V2SpecNotFrozenError(
        f"V2_SPEC_NOT_FROZEN: spec status is {resolved.status!r}"
    )


def compute_whole_share_deviation_pp(
    equity_usd: float,
    target_weights: Mapping[str, float],
    prices_usd: Mapping[str, float],
) -> float:
    """Return whole-share L1 weight deviation in percentage points (``§4``)."""

    if not _is_positive_finite_number(equity_usd):
        raise ValueError("INVALID_EQUITY_USD")
    if not isinstance(target_weights, Mapping) or not target_weights:
        raise ValueError("INVALID_TARGET_WEIGHTS")
    if not isinstance(prices_usd, Mapping):
        raise ValueError("INVALID_PRICES_USD")

    shares: dict[str, int] = {}
    for symbol, weight in target_weights.items():
        if not isinstance(symbol, str) or not symbol:
            raise ValueError("INVALID_TARGET_WEIGHT_SYMBOL")
        if not _is_non_negative_finite_number(weight):
            raise ValueError(f"INVALID_TARGET_WEIGHT_{symbol}")
        price = prices_usd.get(symbol)
        if not _is_positive_finite_number(price):
            raise ValueError(f"INVALID_PRICE_{symbol}")
        try:
            shares[symbol] = int(
                (Decimal(str(equity_usd)) * Decimal(str(weight)))
                // Decimal(str(price))
            )
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"INVALID_WHOLE_SHARE_INPUT_{symbol}") from exc

    invested = sum(shares[symbol] * float(prices_usd[symbol]) for symbol in target_weights)
    idle_cash_weight = max(0.0, float(equity_usd) - invested) / float(equity_usd)
    deviation = sum(
        abs((shares[symbol] * float(prices_usd[symbol])) / float(equity_usd) - float(weight))
        for symbol, weight in target_weights.items()
    )
    return (deviation + idle_cash_weight) * 100.0


def build_v2_simplified_target_weights(
    *,
    spec: V2PolicySpec,
    regime_risk_on: bool,
    lambda_eff: float,
) -> dict[str, float]:
    """Build the pre-registered ``core_two_sleeve_plus_cash`` fallback weights."""

    if not isinstance(spec, V2PolicySpec):
        raise V2PolicySpecError("V2_SPEC_INVALID: expected V2PolicySpec")
    if not isinstance(regime_risk_on, bool):
        raise ValueError("INVALID_REGIME_RISK_ON")
    if not _is_non_negative_finite_number(lambda_eff) or float(lambda_eff) > 1.0:
        raise ValueError("INVALID_LAMBDA_EFF")

    representability = spec.spec.get("whole_share_representability")
    if not isinstance(representability, Mapping):
        raise V2PolicySpecError("V2_SPEC_INVALID: whole_share_representability is required")
    fallback = representability.get("simplified_fallback")
    if not isinstance(fallback, Mapping):
        raise V2PolicySpecError("V2_SPEC_INVALID: simplified_fallback is required")
    if fallback.get("mode") != "core_two_sleeve_plus_cash":
        raise V2PolicySpecError("V2_SPEC_INVALID: unsupported simplified fallback mode")
    if fallback.get("bucket_a_proxy") != "QLD_OR_SHY_BY_REGIME":
        raise V2PolicySpecError("V2_SPEC_INVALID: unsupported bucket-A proxy")
    if not spec.policy.core_equity:
        raise V2PolicySpecError("V2_SPEC_INVALID: core_equity is required")

    bucket_a_symbol = spec.policy.core_equity[0][0]
    cash_proxy = spec.policy.cash_proxy
    bucket_b_symbol = spec.bucket_b_symbol
    bucket_b_weight = float(spec.bucket_b_weight)
    lambda_value = float(lambda_eff)

    weights: dict[str, float] = {}

    def _add(symbol: str, weight: float) -> None:
        if weight > 0.0:
            weights[symbol] = weights.get(symbol, 0.0) + weight

    _add(bucket_a_symbol if regime_risk_on else cash_proxy, (1.0 - bucket_b_weight) * lambda_value)
    _add(bucket_b_symbol, bucket_b_weight * lambda_value)
    _add(cash_proxy, 1.0 - lambda_value)
    return {symbol: weights[symbol] for symbol in sorted(weights)}


@dataclass(frozen=True)
class V2PaperOrderProposal:
    """One whole-share proposal in an isolated V2 paper cycle."""

    symbol: str
    current_shares: int
    raw_target_shares: int
    final_target_shares: int
    delta_shares: int
    price_usd: float
    target_weight: float
    current_weight: float
    estimated_notional_usd: float
    estimated_commission_usd: float
    suppressed_by_od12: bool
    suppressed_by_v7: bool
    trimmed_for_settled_cash: bool


@dataclass(frozen=True)
class V2PaperCyclePlan:
    """Deterministic plan for one V2 paper cycle."""

    config_valid: bool
    config_errors: tuple[str, ...]
    spec_digest: str
    spec_version: str
    spec_status: str
    spec_frozen: bool
    dry_run_with_draft_spec: bool
    policy_id: str
    policy_digest: str
    risk_tier: str
    frozen_paper_nav_usd: float
    nav_s: float
    ending_equity_usd: float
    settled_cash_usd: float
    rebalance: bool
    hwm_update: FlowAdjustedHwmUpdate | None
    scaling_decision: CapitalScalingDecision | None
    decision_card_amounts: Mapping[str, float]
    portfolio_target: V2PortfolioTarget | None
    lambda_eff: float | None
    full_target_weights: Mapping[str, float]
    effective_target_weights: Mapping[str, float]
    used_simplified_fallback: bool
    full_deviation_pp: float
    effective_deviation_pp: float
    v7_spread_collar_tripped: bool
    v7_spread_reasons: tuple[str, ...]
    half_spreads_bps: Mapping[str, float]
    proposals: Mapping[str, V2PaperOrderProposal]
    order_intents: tuple[OrderIntent, ...]
    projected_settled_cash_usd: float
    cost_drift: ExecutionCostDriftReport | None
    twr_ladder: TwrCapitalLadderReport | None
    promotion_paused: bool
    notices: tuple[str, ...]
    fail_closed_reasons: tuple[str, ...]
    safety_invariants: Mapping[str, Any]

    @property
    def ok(self) -> bool:
        """A plan is usable only when configuration, safety, and quotes all pass."""

        return bool(
            self.config_valid
            and not self.fail_closed_reasons
            and not self.v7_spread_collar_tripped
        )

    @property
    def can_submit_orders(self) -> bool:
        """Whether retained order intents may be submitted through HB1.

        When V7 trips, buys are already suppressed and only risk-reducing sells
        remain in ``order_intents``; those reductions stay eligible for
        submission as long as configuration and non-V7 safety checks passed.
        """

        if not self.config_valid or self.fail_closed_reasons or not self.order_intents:
            return False
        if self.v7_spread_collar_tripped:
            return all(intent.side == "sell" for intent in self.order_intents)
        return True


@dataclass(frozen=True)
class V2PaperCycleExecutionResult:
    """Outcome of one paper cycle after HB1 pre-submit composition."""

    plan: V2PaperCyclePlan
    submitted_reports: tuple[ExecutionReport, ...]
    blocked_decisions: tuple[V2PreSubmitDecision, ...]
    session_rejected_reasons: tuple[str, ...]
    orders_placed: int
    ok: bool
    rejected_reports: tuple[ExecutionReport, ...] = ()


def _safety_invariants(config: V2PaperServiceConfig) -> dict[str, Any]:
    return {
        "live": False,
        "paper_enabled": config.paper_enabled,
        "dry_run_only": config.dry_run_only,
        "pilot_live": False,
        "kelly_applied": False,
        "stop_loss_return_rule": False,
        "external_reserve_h_usd": 0.0,
        "whole_shares_only": True,
        "cash_only": True,
    }


def _empty_plan(
    config: V2PaperServiceConfig,
    reasons: Iterable[str],
    *,
    spec: V2PolicySpec | None = None,
    ending_equity_usd: float = 0.0,
    settled_cash_usd: float = 0.0,
    nav_s: float = 0.0,
    rebalance: bool = True,
    hwm_update: FlowAdjustedHwmUpdate | None = None,
    scaling_decision: CapitalScalingDecision | None = None,
    decision_card_amounts: Mapping[str, float] | None = None,
    portfolio_target: V2PortfolioTarget | None = None,
    lambda_eff: float | None = None,
    full_target_weights: Mapping[str, float] | None = None,
    effective_target_weights: Mapping[str, float] | None = None,
    used_simplified_fallback: bool = False,
    full_deviation_pp: float = 0.0,
    effective_deviation_pp: float = 0.0,
    v7_spread_collar_tripped: bool = False,
    v7_spread_reasons: Iterable[str] = (),
    half_spreads_bps: Mapping[str, float] | None = None,
    proposals: Mapping[str, V2PaperOrderProposal] | None = None,
    order_intents: Iterable[OrderIntent] = (),
    projected_settled_cash_usd: float = 0.0,
    cost_drift: ExecutionCostDriftReport | None = None,
    twr_ladder: TwrCapitalLadderReport | None = None,
    promotion_paused: bool = True,
    notices: Iterable[str] = (),
) -> V2PaperCyclePlan:
    config_errors = validate_v2_paper_service_config(config)
    reason_tuple = tuple(dict.fromkeys(str(reason) for reason in reasons))
    if spec is None:
        spec_digest = ""
        spec_version = ""
        spec_status = ""
        spec_frozen = False
        dry_run_with_draft_spec = False
        policy_id = ""
        policy_digest = ""
    else:
        spec_digest = spec.spec_digest
        spec_version = str(spec.spec.get("spec_version") or "")
        spec_status = spec.status
        spec_frozen = spec.status == _FROZEN_STATUS
        dry_run_with_draft_spec = bool(
            spec.status == _DRAFT_STATUS
            and config.dry_run_only
            and config.allow_draft_spec_for_dry_run
            and not config.paper_enabled
        )
        policy_id = spec.policy.policy_id
        policy_digest = spec.policy.policy_digest()
    return V2PaperCyclePlan(
        config_valid=not config_errors,
        config_errors=config_errors,
        spec_digest=spec_digest,
        spec_version=spec_version,
        spec_status=spec_status,
        spec_frozen=spec_frozen,
        dry_run_with_draft_spec=dry_run_with_draft_spec,
        policy_id=policy_id,
        policy_digest=policy_digest,
        risk_tier=config.risk_tier,
        frozen_paper_nav_usd=config.frozen_paper_nav_usd,
        nav_s=nav_s,
        ending_equity_usd=ending_equity_usd,
        settled_cash_usd=settled_cash_usd,
        rebalance=rebalance,
        hwm_update=hwm_update,
        scaling_decision=scaling_decision,
        decision_card_amounts=dict(decision_card_amounts or {}),
        portfolio_target=portfolio_target,
        lambda_eff=lambda_eff,
        full_target_weights=dict(full_target_weights or {}),
        effective_target_weights=dict(effective_target_weights or {}),
        used_simplified_fallback=used_simplified_fallback,
        full_deviation_pp=full_deviation_pp,
        effective_deviation_pp=effective_deviation_pp,
        v7_spread_collar_tripped=v7_spread_collar_tripped,
        v7_spread_reasons=tuple(v7_spread_reasons),
        half_spreads_bps=dict(half_spreads_bps or {}),
        proposals=dict(proposals or {}),
        order_intents=tuple(order_intents),
        projected_settled_cash_usd=projected_settled_cash_usd,
        cost_drift=cost_drift,
        twr_ladder=twr_ladder,
        promotion_paused=promotion_paused,
        notices=tuple(dict.fromkeys(notices)),
        fail_closed_reasons=reason_tuple,
        safety_invariants=_safety_invariants(config),
    )


def _parse_current_shares(current_shares: object) -> tuple[dict[str, int] | None, list[str]]:
    if not isinstance(current_shares, Mapping):
        return None, ["INVALID_CURRENT_SHARES"]
    parsed: dict[str, int] = {}
    reasons: list[str] = []
    for symbol, quantity in current_shares.items():
        if (
            not isinstance(symbol, str)
            or not symbol
            or symbol != symbol.strip()
            or any(ch.isspace() for ch in symbol)
        ):
            reasons.append("INVALID_CURRENT_SHARES_SYMBOL")
            continue
        normalized = symbol.upper()
        if not _is_non_negative_int(quantity):
            reasons.append(f"INVALID_CURRENT_SHARES_{normalized}")
            continue
        if normalized in parsed:
            reasons.append(f"DUPLICATE_CURRENT_SHARES_{normalized}")
            continue
        parsed[normalized] = quantity
    return parsed, reasons


def _parse_prices(
    prices_usd: object,
    required_symbols: Iterable[str],
) -> tuple[dict[str, float] | None, list[str]]:
    if not isinstance(prices_usd, Mapping):
        return None, ["INVALID_PRICES_USD"]
    normalized_prices: dict[str, object] = {}
    reasons: list[str] = []
    for symbol, price in prices_usd.items():
        if (
            not isinstance(symbol, str)
            or not symbol
            or symbol != symbol.strip()
            or any(ch.isspace() for ch in symbol)
        ):
            reasons.append("INVALID_PRICE_SYMBOL")
            continue
        normalized = symbol.upper()
        if normalized in normalized_prices:
            reasons.append(f"DUPLICATE_PRICE_{normalized}")
            continue
        normalized_prices[normalized] = price

    parsed: dict[str, float] = {}
    for symbol in required_symbols:
        price = normalized_prices.get(symbol)
        if not _is_positive_finite_number(price):
            reasons.append(f"INVALID_PRICE_{symbol}")
            continue
        parsed[symbol] = float(price)
    return parsed, reasons


def _nav_s_for_cycle(
    *,
    spec: V2PolicySpec,
    prior_net_deposits_usd: float,
    flows: Sequence[ExternalCashFlow],
    session_ledger_navs: Sequence[float] | None,
) -> tuple[float | None, list[str]]:
    scaling_section = spec.spec.get("capital_scaling")
    if not isinstance(scaling_section, Mapping):
        return None, ["V2_SPEC_INVALID_CAPITAL_SCALING"]
    mode = scaling_section.get("smoothing_mode")
    try:
        if mode == "net_deposits":
            return (
                nav_s_from_net_deposits(
                    [prior_net_deposits_usd, *(flow.amount_usd for flow in flows)]
                ),
                [],
            )
        if mode == "mean_63_sessions":
            if session_ledger_navs is None:
                return None, ["MISSING_SESSION_LEDGER_NAVS"]
            if isinstance(session_ledger_navs, (str, bytes)) or not isinstance(
                session_ledger_navs, Sequence
            ):
                return None, ["INVALID_SESSION_LEDGER_NAVS"]
            return nav_s_from_mean(list(session_ledger_navs)), []
    except (TypeError, ValueError):
        return None, ["NAV_S_UNAVAILABLE"]
    return None, ["UNKNOWN_NAV_S_SMOOTHING_MODE"]


def _optional_cycle_reports(
    *,
    fill_observations: Iterable[FillCostObservation],
    cost_drift_config: ExecutionCostDriftConfig | None,
    nav_observations: Iterable[NavCashFlowObservation],
) -> tuple[
    ExecutionCostDriftReport | None,
    TwrCapitalLadderReport | None,
    list[str],
]:
    reasons: list[str] = []
    fill_list = list(fill_observations)
    cost_drift: ExecutionCostDriftReport | None = None
    if fill_list:
        try:
            cost_drift = evaluate_execution_cost_drift(
                fill_list,
                config=cost_drift_config,
            )
        except (AttributeError, TypeError, ValueError):
            reasons.append("INVALID_COST_DRIFT_CONFIG")
    nav_list = list(nav_observations)
    twr_ladder: TwrCapitalLadderReport | None = None
    if nav_list:
        try:
            twr_ladder = evaluate_twr_and_capital_ladder(nav_list)
        except (AttributeError, TypeError, ValueError):
            reasons.append("INVALID_TWR_LADDER_INPUT")
    return cost_drift, twr_ladder, reasons


def _buy_cash_required(
    current_shares: int,
    target_shares: int,
    price_usd: float,
    pricing_plan: str,
) -> float:
    if target_shares <= current_shares:
        return 0.0
    delta = target_shares - current_shares
    return delta * price_usd + estimate_ibkr_commission_usd(
        delta,
        price_usd,
        pricing_plan=pricing_plan,
    )


def _total_buy_cash(
    targets: Mapping[str, int],
    current_shares: Mapping[str, int],
    prices: Mapping[str, float],
    pricing_plan: str,
) -> float:
    return sum(
        _buy_cash_required(
            current_shares.get(symbol, 0),
            targets[symbol],
            prices[symbol],
            pricing_plan,
        )
        for symbol in targets
    )


def _apply_v2_settled_cash_cap(
    *,
    gated_target: Mapping[str, int],
    current_shares: Mapping[str, int],
    prices: Mapping[str, float],
    target_weights: Mapping[str, float],
    equity_usd: float,
    settled_cash_usd: float,
    pricing_plan: str,
) -> tuple[dict[str, int], dict[str, bool], float]:
    """Scale positive buy deltas to fit settled cash; unsettled sells never count."""

    symbols = tuple(sorted(gated_target))
    final_target = dict(gated_target)

    def total_buy_cash(targets: Mapping[str, int]) -> float:
        return _total_buy_cash(targets, current_shares, prices, pricing_plan)

    initial_cash = total_buy_cash(final_target)
    if initial_cash <= settled_cash_usd:
        return final_target, {symbol: False for symbol in symbols}, max(
            0.0, settled_cash_usd - initial_cash
        )

    buy_deltas = {
        symbol: max(0, gated_target[symbol] - current_shares.get(symbol, 0))
        for symbol in symbols
    }
    lo, hi = 0.0, 1.0
    for _ in range(48):
        mid = 0.5 * (lo + hi)
        candidate = {
            symbol: current_shares.get(symbol, 0) + math.floor(mid * buy_deltas[symbol])
            if buy_deltas[symbol] > 0
            else gated_target[symbol]
            for symbol in symbols
        }
        if total_buy_cash(candidate) <= settled_cash_usd:
            lo = mid
        else:
            hi = mid

    final_target = {
        symbol: current_shares.get(symbol, 0) + math.floor(lo * buy_deltas[symbol])
        if buy_deltas[symbol] > 0
        else gated_target[symbol]
        for symbol in symbols
    }

    # Add up to one residual rounded share per buying sleeve when cash allows.
    for _ in range(len(symbols)):
        candidates = [
            symbol
            for symbol in symbols
            if final_target[symbol] < gated_target[symbol]
            and target_weights.get(symbol, 0.0) > 0.0
            and total_buy_cash({**final_target, symbol: final_target[symbol] + 1})
            <= settled_cash_usd
        ]
        if not candidates:
            break
        top_up_symbol = min(
            candidates,
            key=lambda symbol: (
                (
                    (final_target[symbol] * prices[symbol])
                    / equity_usd
                )
                / target_weights[symbol],
                symbol,
            ),
        )
        final_target[top_up_symbol] += 1

    trimmed = {
        symbol: final_target[symbol] < gated_target[symbol] for symbol in symbols
    }
    remaining = max(0.0, settled_cash_usd - total_buy_cash(final_target))
    return final_target, trimmed, remaining


def _limit_price_from_quotes(
    quotes: Mapping[str, V2QuoteSnapshot] | None,
    symbol: str,
    side: str,
) -> float | None:
    if not isinstance(quotes, Mapping):
        return None
    snapshot = quotes.get(symbol)
    if not isinstance(snapshot, V2QuoteSnapshot) or snapshot.symbol != symbol:
        return None
    price = snapshot.bid_usd if side == "sell" else snapshot.ask_usd
    if not _is_positive_finite_number(price):
        return None
    return float(price)


def _extend_unique(target: list[str], values: Iterable[str]) -> None:
    for value in values:
        if value not in target:
            target.append(value)


@dataclass(frozen=True)
class _PreparedCycleInputs:
    resolved_spec: V2PolicySpec
    flow_list: list[ExternalCashFlow]
    split_list: list[CorporateActionSplit]
    parsed_shares: dict[str, int]
    nav_s: float
    ending_equity_usd: float
    settled_cash_usd: float


@dataclass(frozen=True)
class _EvaluatedCycleContext:
    hwm_update: FlowAdjustedHwmUpdate
    scaling_decision: CapitalScalingDecision
    decision_card_amounts: dict[str, float]
    notices: list[str]
    no_new_risk: bool
    pause_new_money: bool
    bucket_a_regime_risk_on: bool
    portfolio_target: V2PortfolioTarget


@dataclass(frozen=True)
class _ResolvedTargetAllocation:
    lambda_eff: float
    full_target_weights: dict[str, float]
    effective_target_weights: dict[str, float]
    used_simplified_fallback: bool
    full_deviation_pp: float
    effective_deviation_pp: float
    parsed_prices: dict[str, float]


def _prepare_cycle_inputs(
    *,
    config: V2PaperServiceConfig,
    prior_hwm_state: FlowAdjustedHwmState,
    prior_net_deposits_usd: float,
    ending_equity_usd: float,
    settled_cash_usd: float,
    current_shares: Mapping[str, int],
    spec: V2PolicySpec | None,
    spec_path: str | Path | None,
    rebalance: bool,
    flows: Iterable[ExternalCashFlow],
    splits: Iterable[CorporateActionSplit],
    session_ledger_navs: Sequence[float] | None,
    order_type: str,
    require_frozen_spec: bool,
) -> tuple[_PreparedCycleInputs | None, V2PaperCyclePlan | None]:
    config_errors = validate_v2_paper_service_config(config)
    if config_errors:
        return None, _empty_plan(
            config,
            config_errors,
            ending_equity_usd=ending_equity_usd,
            settled_cash_usd=settled_cash_usd,
            rebalance=rebalance,
        )
    if not isinstance(prior_hwm_state, FlowAdjustedHwmState):
        return None, _empty_plan(
            config,
            ("INVALID_PRIOR_HWM_STATE",),
            ending_equity_usd=ending_equity_usd,
            settled_cash_usd=settled_cash_usd,
            rebalance=rebalance,
        )
    if not _is_zero_reserve(prior_hwm_state.external_reserve_h_usd):
        return None, _empty_plan(
            config,
            ("EXTERNAL_RESERVE_H_MUST_BE_ZERO",),
            ending_equity_usd=ending_equity_usd,
            settled_cash_usd=settled_cash_usd,
            rebalance=rebalance,
        )

    allow_draft = bool(
        not require_frozen_spec
        and config.dry_run_only
        and config.allow_draft_spec_for_dry_run
        and not config.paper_enabled
    )
    try:
        resolved_spec = resolve_v2_paper_spec(
            spec,
            spec_path=spec_path,
            allow_draft=allow_draft,
        )
    except V2SpecNotFrozenError:
        return None, _empty_plan(
            config,
            ("V2_SPEC_NOT_FROZEN",),
            ending_equity_usd=ending_equity_usd,
            settled_cash_usd=settled_cash_usd,
            rebalance=rebalance,
        )
    except V2PolicySpecError:
        return None, _empty_plan(
            config,
            ("V2_POLICY_SPEC_ERROR",),
            ending_equity_usd=ending_equity_usd,
            settled_cash_usd=settled_cash_usd,
            rebalance=rebalance,
        )
    except (OSError, ValueError):
        return None, _empty_plan(
            config,
            ("V2_SPEC_LOAD_FAILED",),
            ending_equity_usd=ending_equity_usd,
            settled_cash_usd=settled_cash_usd,
            rebalance=rebalance,
        )

    try:
        flow_list = list(flows)
        split_list = list(splits)
    except TypeError:
        return None, _empty_plan(
            config,
            ("INVALID_FLOWS_OR_SPLITS",),
            ending_equity_usd=ending_equity_usd,
            settled_cash_usd=settled_cash_usd,
            rebalance=rebalance,
        )
    if not all(isinstance(flow, ExternalCashFlow) for flow in flow_list):
        return None, _empty_plan(
            config,
            ("INVALID_CASH_FLOW_INPUT",),
            ending_equity_usd=ending_equity_usd,
            settled_cash_usd=settled_cash_usd,
            rebalance=rebalance,
        )
    if not all(isinstance(split, CorporateActionSplit) for split in split_list):
        return None, _empty_plan(
            config,
            ("INVALID_SPLIT_INPUT",),
            ending_equity_usd=ending_equity_usd,
            settled_cash_usd=settled_cash_usd,
            rebalance=rebalance,
        )

    input_reasons: list[str] = []
    if not _is_positive_finite_number(ending_equity_usd):
        input_reasons.append("INVALID_ENDING_EQUITY_USD")
    if not _is_non_negative_finite_number(settled_cash_usd):
        input_reasons.append("INVALID_SETTLED_CASH_USD")
    if not isinstance(order_type, str) or order_type not in {"market", "limit"}:
        input_reasons.append("INVALID_ORDER_TYPE")
    parsed_shares, share_reasons = _parse_current_shares(current_shares)
    input_reasons.extend(share_reasons)
    if input_reasons or parsed_shares is None:
        return None, _empty_plan(
            config,
            input_reasons,
            spec=resolved_spec,
            ending_equity_usd=(
                ending_equity_usd if _is_positive_finite_number(ending_equity_usd) else 0.0
            ),
            settled_cash_usd=(
                settled_cash_usd if _is_non_negative_finite_number(settled_cash_usd) else 0.0
            ),
            rebalance=rebalance,
        )

    nav_s, nav_reasons = _nav_s_for_cycle(
        spec=resolved_spec,
        prior_net_deposits_usd=prior_net_deposits_usd,
        flows=flow_list,
        session_ledger_navs=session_ledger_navs,
    )
    if nav_s is None:
        return None, _empty_plan(
            config,
            nav_reasons,
            spec=resolved_spec,
            ending_equity_usd=float(ending_equity_usd),
            settled_cash_usd=float(settled_cash_usd),
            rebalance=rebalance,
        )

    return (
        _PreparedCycleInputs(
            resolved_spec=resolved_spec,
            flow_list=flow_list,
            split_list=split_list,
            parsed_shares=parsed_shares,
            nav_s=nav_s,
            ending_equity_usd=float(ending_equity_usd),
            settled_cash_usd=float(settled_cash_usd),
        ),
        None,
    )


def _evaluate_hwm_scaling_and_signals(
    *,
    config: V2PaperServiceConfig,
    prepared: _PreparedCycleInputs,
    prior_hwm_state: FlowAdjustedHwmState,
    prior_scaling_state: CapitalScalingState | None,
    monthly_total_returns: Mapping[str, Iterable[float]],
    spy_daily_closes: Iterable[float],
    prior_regime_risk_on: bool,
    rebalance: bool,
    owner_confirmed: bool,
    initial_peak_nav_s: float | None,
) -> tuple[_EvaluatedCycleContext | None, V2PaperCyclePlan | None]:
    resolved_spec = prepared.resolved_spec
    scaling_cfg = resolved_spec.capital_scaling_config(config.risk_tier)
    try:
        hwm_update = advance_flow_adjusted_hwm(
            prior_hwm_state,
            ending_equity_usd=prepared.ending_equity_usd,
            flows=prepared.flow_list,
            splits=prepared.split_list,
            tier_loss_budget_d=scaling_cfg.dd_budget,
        )
    except (TypeError, ValueError):
        return None, _empty_plan(
            config,
            ("HWM_UPDATE_FAILED",),
            spec=resolved_spec,
            ending_equity_usd=prepared.ending_equity_usd,
            settled_cash_usd=prepared.settled_cash_usd,
            nav_s=prepared.nav_s,
            rebalance=rebalance,
        )
    if not hwm_update.ok:
        return None, _empty_plan(
            config,
            hwm_update.fail_closed_reasons,
            spec=resolved_spec,
            ending_equity_usd=prepared.ending_equity_usd,
            settled_cash_usd=prepared.settled_cash_usd,
            nav_s=prepared.nav_s,
            rebalance=rebalance,
            hwm_update=hwm_update,
        )

    if prior_scaling_state is None and not rebalance:
        return None, _empty_plan(
            config,
            ("FIRST_SESSION_MUST_BE_REBALANCE",),
            spec=resolved_spec,
            ending_equity_usd=prepared.ending_equity_usd,
            settled_cash_usd=prepared.settled_cash_usd,
            nav_s=prepared.nav_s,
            rebalance=rebalance,
            hwm_update=hwm_update,
        )
    try:
        scaling_decision = advance_capital_scaling(
            prior_scaling_state,
            config=scaling_cfg,
            curve=resolved_spec.lambda_curve,
            nav_s=prepared.nav_s,
            twr_index=hwm_update.next_state.twr_index,
            rebalance=rebalance,
            owner_confirmed=owner_confirmed,
            initial_peak_index=(
                hwm_update.next_state.twr_peak_index
                if prior_scaling_state is None
                else None
            ),
            initial_peak_nav_s=(
                initial_peak_nav_s
                if initial_peak_nav_s is not None
                else prepared.nav_s
            )
            if prior_scaling_state is None
            else None,
        )
    except (TypeError, ValueError):
        return None, _empty_plan(
            config,
            ("CAPITAL_SCALING_FAILED",),
            spec=resolved_spec,
            ending_equity_usd=prepared.ending_equity_usd,
            settled_cash_usd=prepared.settled_cash_usd,
            nav_s=prepared.nav_s,
            rebalance=rebalance,
            hwm_update=hwm_update,
        )

    decision_card_amounts = scaling_decision.card_amounts(prepared.ending_equity_usd)
    notices: list[str] = []
    if scaling_decision.action is RiskAction.YELLOW:
        notices.append("OD12_YELLOW_ALERT")
    no_new_risk = bool(
        scaling_decision.action is RiskAction.NO_NEW_RISK
        or scaling_decision.state.hold
        or scaling_decision.lambda_eff is None
    )
    if no_new_risk:
        notices.append("OD12_NO_NEW_RISK_NO_AUTO_LIQUIDATE")
    pause_new_money = bool(
        not no_new_risk
        and (
            scaling_decision.action is RiskAction.PAUSE_NEW_MONEY
            or not scaling_decision.new_money_to_risk
        )
    )
    if pause_new_money:
        notices.append("OD12_PAUSE_NEW_MONEY_RISK_BUYS_PAUSED")

    try:
        bucket_a = compute_v2_bucket_a_target_weights(
            monthly_total_returns=monthly_total_returns,
            spy_daily_closes=spy_daily_closes,
            prior_regime_risk_on=prior_regime_risk_on,
            policy=resolved_spec.policy,
        )
    except (TypeError, ValueError):
        return None, _empty_plan(
            config,
            ("V2_SIGNAL_EVALUATION_FAILED",),
            spec=resolved_spec,
            ending_equity_usd=prepared.ending_equity_usd,
            settled_cash_usd=prepared.settled_cash_usd,
            nav_s=prepared.nav_s,
            rebalance=rebalance,
            hwm_update=hwm_update,
            scaling_decision=scaling_decision,
            decision_card_amounts=decision_card_amounts,
            notices=notices,
        )
    if not bucket_a.is_valid:
        return None, _empty_plan(
            config,
            bucket_a.reason_codes,
            spec=resolved_spec,
            ending_equity_usd=prepared.ending_equity_usd,
            settled_cash_usd=prepared.settled_cash_usd,
            nav_s=prepared.nav_s,
            rebalance=rebalance,
            hwm_update=hwm_update,
            scaling_decision=scaling_decision,
            decision_card_amounts=decision_card_amounts,
            notices=notices,
        )
    try:
        portfolio_target = compute_v2_portfolio_target_weights(
            bucket_a=bucket_a,
            bucket_b_symbol=resolved_spec.bucket_b_symbol,
            bucket_b_weight=resolved_spec.bucket_b_weight,
        )
    except (TypeError, ValueError):
        return None, _empty_plan(
            config,
            ("V2_PORTFOLIO_EVALUATION_FAILED",),
            spec=resolved_spec,
            ending_equity_usd=prepared.ending_equity_usd,
            settled_cash_usd=prepared.settled_cash_usd,
            nav_s=prepared.nav_s,
            rebalance=rebalance,
            hwm_update=hwm_update,
            scaling_decision=scaling_decision,
            decision_card_amounts=decision_card_amounts,
            notices=notices,
        )
    if not portfolio_target.is_valid:
        return None, _empty_plan(
            config,
            portfolio_target.reason_codes,
            spec=resolved_spec,
            ending_equity_usd=prepared.ending_equity_usd,
            settled_cash_usd=prepared.settled_cash_usd,
            nav_s=prepared.nav_s,
            rebalance=rebalance,
            hwm_update=hwm_update,
            scaling_decision=scaling_decision,
            decision_card_amounts=decision_card_amounts,
            notices=notices,
            portfolio_target=portfolio_target,
        )

    return (
        _EvaluatedCycleContext(
            hwm_update=hwm_update,
            scaling_decision=scaling_decision,
            decision_card_amounts=decision_card_amounts,
            notices=notices,
            no_new_risk=no_new_risk,
            pause_new_money=pause_new_money,
            bucket_a_regime_risk_on=bucket_a.regime_risk_on,
            portfolio_target=portfolio_target,
        ),
        None,
    )


def _resolve_effective_targets(
    *,
    config: V2PaperServiceConfig,
    prepared: _PreparedCycleInputs,
    evaluated: _EvaluatedCycleContext,
    prices_usd: Mapping[str, float],
    rebalance: bool,
    cost_drift: ExecutionCostDriftReport | None,
    twr_ladder: TwrCapitalLadderReport | None,
    report_reasons: Sequence[str],
) -> tuple[_ResolvedTargetAllocation | None, V2PaperCyclePlan | None]:
    resolved_spec = prepared.resolved_spec
    cash_proxy = resolved_spec.policy.cash_proxy
    lambda_eff = float(evaluated.scaling_decision.lambda_eff)

    full_target_weights: dict[str, float] = {}
    for symbol, weight in evaluated.portfolio_target.target_weights.items():
        full_target_weights[symbol] = full_target_weights.get(symbol, 0.0) + (
            lambda_eff * float(weight)
        )
    full_target_weights[cash_proxy] = full_target_weights.get(cash_proxy, 0.0) + (
        1.0 - lambda_eff
    )
    full_target_weights = {
        symbol: weight
        for symbol, weight in sorted(full_target_weights.items())
        if weight > 0.0
    }

    simplified_candidates = [
        resolved_spec.policy.core_equity[0][0],
        resolved_spec.bucket_b_symbol,
        cash_proxy,
    ]
    required_price_symbols = sorted(
        set(full_target_weights)
        | set(simplified_candidates)
        | set(prepared.parsed_shares)
        | {cash_proxy}
    )
    parsed_prices, price_reasons = _parse_prices(
        prices_usd,
        required_price_symbols,
    )
    if parsed_prices is None or price_reasons:
        return None, _empty_plan(
            config,
            (*price_reasons, *report_reasons),
            spec=resolved_spec,
            ending_equity_usd=prepared.ending_equity_usd,
            settled_cash_usd=prepared.settled_cash_usd,
            nav_s=prepared.nav_s,
            rebalance=rebalance,
            hwm_update=evaluated.hwm_update,
            scaling_decision=evaluated.scaling_decision,
            decision_card_amounts=evaluated.decision_card_amounts,
            portfolio_target=evaluated.portfolio_target,
            lambda_eff=lambda_eff,
            full_target_weights=full_target_weights,
            cost_drift=cost_drift,
            twr_ladder=twr_ladder,
            notices=evaluated.notices,
        )

    try:
        full_deviation_pp = compute_whole_share_deviation_pp(
            prepared.ending_equity_usd,
            full_target_weights,
            parsed_prices,
        )
    except ValueError:
        return None, _empty_plan(
            config,
            ("WHOLE_SHARE_DEVIATION_FAILED", *report_reasons),
            spec=resolved_spec,
            ending_equity_usd=prepared.ending_equity_usd,
            settled_cash_usd=prepared.settled_cash_usd,
            nav_s=prepared.nav_s,
            rebalance=rebalance,
            hwm_update=evaluated.hwm_update,
            scaling_decision=evaluated.scaling_decision,
            decision_card_amounts=evaluated.decision_card_amounts,
            portfolio_target=evaluated.portfolio_target,
            lambda_eff=lambda_eff,
            full_target_weights=full_target_weights,
            cost_drift=cost_drift,
            twr_ladder=twr_ladder,
            notices=evaluated.notices,
        )

    representability = resolved_spec.spec["whole_share_representability"]
    raw_max_deviation = representability.get("max_deviation_pct_points")
    if not _is_non_negative_finite_number(raw_max_deviation):
        return None, _empty_plan(
            config,
            ("V2_SPEC_INVALID_MAX_DEVIATION", *report_reasons),
            spec=resolved_spec,
            ending_equity_usd=prepared.ending_equity_usd,
            settled_cash_usd=prepared.settled_cash_usd,
            nav_s=prepared.nav_s,
            rebalance=rebalance,
            hwm_update=evaluated.hwm_update,
            scaling_decision=evaluated.scaling_decision,
            decision_card_amounts=evaluated.decision_card_amounts,
            portfolio_target=evaluated.portfolio_target,
            lambda_eff=lambda_eff,
            full_target_weights=full_target_weights,
            cost_drift=cost_drift,
            twr_ladder=twr_ladder,
            notices=evaluated.notices,
        )
    max_deviation = float(raw_max_deviation)
    effective_target_weights = full_target_weights
    effective_deviation_pp = full_deviation_pp
    used_simplified_fallback = False
    if full_deviation_pp > max_deviation:
        try:
            effective_target_weights = build_v2_simplified_target_weights(
                spec=resolved_spec,
                regime_risk_on=evaluated.bucket_a_regime_risk_on,
                lambda_eff=lambda_eff,
            )
            effective_deviation_pp = compute_whole_share_deviation_pp(
                prepared.ending_equity_usd,
                effective_target_weights,
                parsed_prices,
            )
        except (V2PolicySpecError, ValueError):
            return None, _empty_plan(
                config,
                ("WHOLE_SHARE_SIMPLIFIED_FALLBACK_FAILED", *report_reasons),
                spec=resolved_spec,
                ending_equity_usd=prepared.ending_equity_usd,
                settled_cash_usd=prepared.settled_cash_usd,
                nav_s=prepared.nav_s,
                rebalance=rebalance,
                hwm_update=evaluated.hwm_update,
                scaling_decision=evaluated.scaling_decision,
                decision_card_amounts=evaluated.decision_card_amounts,
                portfolio_target=evaluated.portfolio_target,
                lambda_eff=lambda_eff,
                full_target_weights=full_target_weights,
                full_deviation_pp=full_deviation_pp,
                cost_drift=cost_drift,
                twr_ladder=twr_ladder,
                notices=evaluated.notices,
            )
        used_simplified_fallback = True
        fallback_section = representability.get("simplified_fallback")
        emit_notice = (
            isinstance(fallback_section, Mapping)
            and fallback_section.get("emit_console_notice") is True
        )
        if emit_notice:
            evaluated.notices.append("WHOLE_SHARE_SIMPLIFIED_FALLBACK_ACTIVE")

    return (
        _ResolvedTargetAllocation(
            lambda_eff=lambda_eff,
            full_target_weights=full_target_weights,
            effective_target_weights=effective_target_weights,
            used_simplified_fallback=used_simplified_fallback,
            full_deviation_pp=full_deviation_pp,
            effective_deviation_pp=effective_deviation_pp,
            parsed_prices=parsed_prices,
        ),
        None,
    )


def _compute_execution_prices(
    *,
    active_symbols: Sequence[str],
    parsed_shares: Mapping[str, int],
    gated_target: Mapping[str, int],
    parsed_prices: Mapping[str, float],
    quotes: Mapping[str, V2QuoteSnapshot] | None,
    order_type: str,
    max_half_spread_bps: float,
) -> tuple[dict[str, float], dict[str, float], list[str]]:
    buy_prices: dict[str, float] = dict(parsed_prices)
    sell_prices: dict[str, float] = dict(parsed_prices)
    limit_reasons: list[str] = []
    if order_type == "limit":
        buy_prices = {}
        sell_prices = {}
        for symbol in active_symbols:
            current = parsed_shares.get(symbol, 0)
            target = gated_target[symbol]
            if target > current:
                ask_price = _limit_price_from_quotes(quotes, symbol, "buy")
                if ask_price is None:
                    limit_reasons.append(f"MISSING_LIMIT_QUOTE_{symbol}")
                else:
                    buy_prices[symbol] = ask_price
            elif target < current:
                bid_price = _limit_price_from_quotes(quotes, symbol, "sell")
                if bid_price is None:
                    limit_reasons.append(f"MISSING_LIMIT_QUOTE_{symbol}")
                else:
                    sell_prices[symbol] = bid_price
        # The settled-cash cap reads a price for every symbol, including
        # no-trade sleeves; missing limit quotes are already failures above.
        for symbol in active_symbols:
            buy_prices.setdefault(symbol, parsed_prices[symbol])
            sell_prices.setdefault(symbol, parsed_prices[symbol])
    else:
        # Budget market buys against at least the executable ask plus one
        # half-spread collar allowance so settled-cash sizing cannot overshoot.
        market_buy_allowance = 1.0 + (max_half_spread_bps / 10_000.0)
        for symbol in active_symbols:
            current = parsed_shares.get(symbol, 0)
            if gated_target[symbol] > current:
                ask_price = _limit_price_from_quotes(quotes, symbol, "buy")
                base_buy_price = (
                    max(parsed_prices[symbol], ask_price)
                    if ask_price is not None
                    else parsed_prices[symbol]
                )
                buy_prices[symbol] = base_buy_price * market_buy_allowance
    return buy_prices, sell_prices, limit_reasons


def _build_proposals_and_intents(
    *,
    config: V2PaperServiceConfig,
    active_symbols: Sequence[str],
    parsed_shares: Mapping[str, int],
    raw_targets: Mapping[str, int],
    final_target: Mapping[str, int],
    parsed_prices: Mapping[str, float],
    buy_prices: Mapping[str, float],
    sell_prices: Mapping[str, float],
    effective_target_weights: Mapping[str, float],
    ending_equity_usd: float,
    suppressed_by_od12: Mapping[str, bool],
    suppressed_by_v7: Mapping[str, bool],
    trimmed: Mapping[str, bool],
    order_type: str,
    limit_reasons: Sequence[str],
) -> tuple[dict[str, V2PaperOrderProposal], list[OrderIntent]]:
    proposals: dict[str, V2PaperOrderProposal] = {}
    for symbol in active_symbols:
        current = parsed_shares.get(symbol, 0)
        final = final_target[symbol]
        delta = final - current
        price = parsed_prices[symbol]
        # A limit buy actually costs the ask, not the reference price, so the
        # proposal must use the same price map as the settled-cash cap.
        execution_price = buy_prices[symbol] if delta > 0 else price
        proposals[symbol] = V2PaperOrderProposal(
            symbol=symbol,
            current_shares=current,
            raw_target_shares=raw_targets[symbol],
            final_target_shares=final,
            delta_shares=delta,
            price_usd=price,
            target_weight=float(effective_target_weights.get(symbol, 0.0)),
            current_weight=(current * price) / ending_equity_usd,
            estimated_notional_usd=abs(delta) * execution_price,
            estimated_commission_usd=estimate_ibkr_commission_usd(
                abs(delta),
                execution_price,
                pricing_plan=config.commission_schedule,
            ),
            suppressed_by_od12=suppressed_by_od12[symbol],
            suppressed_by_v7=suppressed_by_v7[symbol],
            trimmed_for_settled_cash=trimmed[symbol],
        )

    order_intents: list[OrderIntent] = []
    if not limit_reasons:
        sells = sorted(
            symbol for symbol, proposal in proposals.items() if proposal.delta_shares < 0
        )
        buys = sorted(
            symbol for symbol, proposal in proposals.items() if proposal.delta_shares > 0
        )
        for side, symbols in (("sell", sells), ("buy", buys)):
            for symbol in symbols:
                proposal = proposals[symbol]
                limit_price = sell_prices[symbol] if side == "sell" else buy_prices[symbol]
                order_intents.append(
                    OrderIntent(
                        symbol=symbol,
                        side=side,
                        quantity=float(abs(proposal.delta_shares)),
                        order_type=order_type,
                        limit_price=limit_price if order_type == "limit" else None,
                        time_in_force="DAY",
                        account_id=config.account_id,
                    )
                )
    return proposals, order_intents


def plan_v2_paper_cycle(
    *,
    config: V2PaperServiceConfig,
    prior_hwm_state: FlowAdjustedHwmState,
    prior_scaling_state: CapitalScalingState | None,
    prior_net_deposits_usd: float,
    ending_equity_usd: float,
    settled_cash_usd: float,
    monthly_total_returns: Mapping[str, Iterable[float]],
    spy_daily_closes: Iterable[float],
    prior_regime_risk_on: bool,
    prices_usd: Mapping[str, float],
    current_shares: Mapping[str, int],
    quotes: Mapping[str, V2QuoteSnapshot] | None,
    spec: V2PolicySpec | None = None,
    spec_path: str | Path | None = None,
    rebalance: bool = True,
    owner_confirmed: bool = False,
    flows: Iterable[ExternalCashFlow] = (),
    splits: Iterable[CorporateActionSplit] = (),
    initial_peak_nav_s: float | None = None,
    session_ledger_navs: Sequence[float] | None = None,
    order_type: str = "market",
    fill_observations: Iterable[FillCostObservation] = (),
    cost_drift_config: ExecutionCostDriftConfig | None = None,
    nav_observations: Iterable[NavCashFlowObservation] = (),
    require_frozen_spec: bool | None = None,
) -> V2PaperCyclePlan:
    """Plan one deterministic V2 ``BALANCED_COMPOUNDING`` paper cycle."""

    if require_frozen_spec is None:
        require_frozen_spec = not (
            config.dry_run_only
            and config.allow_draft_spec_for_dry_run
            and not config.paper_enabled
        )

    prepared, early_plan = _prepare_cycle_inputs(
        config=config,
        prior_hwm_state=prior_hwm_state,
        prior_net_deposits_usd=prior_net_deposits_usd,
        ending_equity_usd=ending_equity_usd,
        settled_cash_usd=settled_cash_usd,
        current_shares=current_shares,
        spec=spec,
        spec_path=spec_path,
        rebalance=rebalance,
        flows=flows,
        splits=splits,
        session_ledger_navs=session_ledger_navs,
        order_type=order_type,
        require_frozen_spec=require_frozen_spec,
    )
    if early_plan is not None or prepared is None:
        assert early_plan is not None
        return early_plan

    evaluated, early_plan = _evaluate_hwm_scaling_and_signals(
        config=config,
        prepared=prepared,
        prior_hwm_state=prior_hwm_state,
        prior_scaling_state=prior_scaling_state,
        monthly_total_returns=monthly_total_returns,
        spy_daily_closes=spy_daily_closes,
        prior_regime_risk_on=prior_regime_risk_on,
        rebalance=rebalance,
        owner_confirmed=owner_confirmed,
        initial_peak_nav_s=initial_peak_nav_s,
    )
    if early_plan is not None or evaluated is None:
        assert early_plan is not None
        return early_plan

    resolved_spec = prepared.resolved_spec
    cash_proxy = resolved_spec.policy.cash_proxy
    cost_drift, twr_ladder, report_reasons = _optional_cycle_reports(
        fill_observations=fill_observations,
        cost_drift_config=cost_drift_config,
        nav_observations=nav_observations,
    )

    if not rebalance or evaluated.no_new_risk:
        return _empty_plan(
            config,
            report_reasons,
            spec=resolved_spec,
            ending_equity_usd=prepared.ending_equity_usd,
            settled_cash_usd=prepared.settled_cash_usd,
            nav_s=prepared.nav_s,
            rebalance=rebalance,
            hwm_update=evaluated.hwm_update,
            scaling_decision=evaluated.scaling_decision,
            decision_card_amounts=evaluated.decision_card_amounts,
            portfolio_target=evaluated.portfolio_target,
            lambda_eff=(
                None
                if evaluated.no_new_risk
                else evaluated.scaling_decision.lambda_eff
            ),
            projected_settled_cash_usd=prepared.settled_cash_usd,
            cost_drift=cost_drift,
            twr_ladder=twr_ladder,
            promotion_paused=evaluated.no_new_risk
            or bool(report_reasons)
            or bool(cost_drift is not None and cost_drift.pause_promotion),
            notices=evaluated.notices,
        )

    allocation, early_plan = _resolve_effective_targets(
        config=config,
        prepared=prepared,
        evaluated=evaluated,
        prices_usd=prices_usd,
        rebalance=rebalance,
        cost_drift=cost_drift,
        twr_ladder=twr_ladder,
        report_reasons=report_reasons,
    )
    if early_plan is not None or allocation is None:
        assert early_plan is not None
        return early_plan

    active_symbols = sorted(
        set(allocation.effective_target_weights)
        | {symbol for symbol, quantity in prepared.parsed_shares.items() if quantity > 0}
        | {cash_proxy}
    )
    v7_tripped, v7_reasons, half_spreads = evaluate_v2_spread_collar(
        quotes,
        required_symbols=active_symbols,
        max_half_spread_bps=config.max_half_spread_bps,
    )

    raw_targets: dict[str, int] = {}
    for symbol in active_symbols:
        weight = allocation.effective_target_weights.get(symbol, 0.0)
        if weight <= 0.0:
            raw_targets[symbol] = 0
            continue
        try:
            raw_targets[symbol] = int(
                (Decimal(str(prepared.ending_equity_usd)) * Decimal(str(weight)))
                // Decimal(str(allocation.parsed_prices[symbol]))
            )
        except (InvalidOperation, ValueError):
            return _empty_plan(
                config,
                (f"INVALID_WHOLE_SHARE_TARGET_{symbol}", *report_reasons),
                spec=resolved_spec,
                ending_equity_usd=prepared.ending_equity_usd,
                settled_cash_usd=prepared.settled_cash_usd,
                nav_s=prepared.nav_s,
                rebalance=rebalance,
                hwm_update=evaluated.hwm_update,
                scaling_decision=evaluated.scaling_decision,
                decision_card_amounts=evaluated.decision_card_amounts,
                portfolio_target=evaluated.portfolio_target,
                lambda_eff=allocation.lambda_eff,
                full_target_weights=allocation.full_target_weights,
                effective_target_weights=allocation.effective_target_weights,
                used_simplified_fallback=allocation.used_simplified_fallback,
                full_deviation_pp=allocation.full_deviation_pp,
                effective_deviation_pp=allocation.effective_deviation_pp,
                v7_spread_collar_tripped=v7_tripped,
                v7_spread_reasons=v7_reasons,
                half_spreads_bps=half_spreads,
                cost_drift=cost_drift,
                twr_ladder=twr_ladder,
                notices=evaluated.notices,
            )

    gated_target: dict[str, int] = {}
    suppressed_by_od12: dict[str, bool] = {}
    suppressed_by_v7: dict[str, bool] = {}
    for symbol in active_symbols:
        current = prepared.parsed_shares.get(symbol, 0)
        desired = raw_targets[symbol]
        od12_blocked = (
            evaluated.pause_new_money and symbol != cash_proxy and desired > current
        )
        after_od12 = current if od12_blocked else desired
        v7_blocked = v7_tripped and after_od12 > current
        suppressed_by_od12[symbol] = od12_blocked
        suppressed_by_v7[symbol] = v7_blocked
        gated_target[symbol] = current if v7_blocked else after_od12

    buy_prices, sell_prices, limit_reasons = _compute_execution_prices(
        active_symbols=active_symbols,
        parsed_shares=prepared.parsed_shares,
        gated_target=gated_target,
        parsed_prices=allocation.parsed_prices,
        quotes=quotes,
        order_type=order_type,
        max_half_spread_bps=config.max_half_spread_bps,
    )

    final_target, trimmed, projected_settled_cash = _apply_v2_settled_cash_cap(
        gated_target=gated_target,
        current_shares=prepared.parsed_shares,
        prices=buy_prices,
        target_weights=allocation.effective_target_weights,
        equity_usd=prepared.ending_equity_usd,
        settled_cash_usd=prepared.settled_cash_usd,
        pricing_plan=config.commission_schedule,
    )

    proposals, order_intents = _build_proposals_and_intents(
        config=config,
        active_symbols=active_symbols,
        parsed_shares=prepared.parsed_shares,
        raw_targets=raw_targets,
        final_target=final_target,
        parsed_prices=allocation.parsed_prices,
        buy_prices=buy_prices,
        sell_prices=sell_prices,
        effective_target_weights=allocation.effective_target_weights,
        ending_equity_usd=prepared.ending_equity_usd,
        suppressed_by_od12=suppressed_by_od12,
        suppressed_by_v7=suppressed_by_v7,
        trimmed=trimmed,
        order_type=order_type,
        limit_reasons=limit_reasons,
    )

    fail_closed_reasons = [*report_reasons, *limit_reasons]
    cost_drift_paused = bool(
        cost_drift is not None and cost_drift.pause_promotion
    )
    return _empty_plan(
        config,
        fail_closed_reasons,
        spec=resolved_spec,
        ending_equity_usd=prepared.ending_equity_usd,
        settled_cash_usd=prepared.settled_cash_usd,
        nav_s=prepared.nav_s,
        rebalance=rebalance,
        hwm_update=evaluated.hwm_update,
        scaling_decision=evaluated.scaling_decision,
        decision_card_amounts=evaluated.decision_card_amounts,
        portfolio_target=evaluated.portfolio_target,
        lambda_eff=allocation.lambda_eff,
        full_target_weights=allocation.full_target_weights,
        effective_target_weights=allocation.effective_target_weights,
        used_simplified_fallback=allocation.used_simplified_fallback,
        full_deviation_pp=allocation.full_deviation_pp,
        effective_deviation_pp=allocation.effective_deviation_pp,
        v7_spread_collar_tripped=v7_tripped,
        v7_spread_reasons=v7_reasons,
        half_spreads_bps=half_spreads,
        proposals=proposals,
        order_intents=order_intents,
        projected_settled_cash_usd=projected_settled_cash,
        cost_drift=cost_drift,
        twr_ladder=twr_ladder,
        promotion_paused=bool(report_reasons)
        or cost_drift_paused
        or bool(limit_reasons)
        or v7_tripped,
        notices=evaluated.notices,
    )


def build_v2_paper_execution_port(
    delegate: ExecutionPort,
    *,
    config: V2PaperServiceConfig,
    spec: V2PolicySpec | None = None,
    spec_path: str | Path | None = None,
    load_halt_marker: Callable[[], object],
    load_heartbeat_observations: Callable[[], Sequence[object]],
    load_capital_scaling_decision: Callable[[], CapitalScalingDecision | None],
    load_paper_positions: Callable[[], object] | None = None,
    calendar_name: str = "NYSE",
    timezone_name: str = "America/New_York",
    now: Callable[[], datetime] | None = None,
) -> V2PreSubmitGuardedExecutionPort:
    """Compose the V2 guard with the submit-time session guard for paper."""

    errors = validate_v2_paper_service_config(config)
    if errors:
        raise ValueError("V2_PAPER_CONFIG_INVALID: " + ", ".join(errors))
    allow_draft = bool(
        config.dry_run_only
        and config.allow_draft_spec_for_dry_run
        and not config.paper_enabled
    )
    resolved_spec = resolve_v2_paper_spec(
        spec,
        spec_path=spec_path,
        allow_draft=allow_draft,
    )
    guard_config = config.to_pre_submit_guard_config(
        defensive_symbols=frozenset({resolved_spec.policy.cash_proxy})
    )
    return build_v2_guarded_execution_port(
        delegate,
        config=guard_config,
        load_halt_marker=load_halt_marker,
        load_heartbeat_observations=load_heartbeat_observations,
        load_capital_scaling_decision=load_capital_scaling_decision,
        pilot_wiring=None,
        load_paper_positions=load_paper_positions,
        calendar_name=calendar_name,
        timezone_name=timezone_name,
        now=now,
    )


def execute_v2_paper_cycle(
    *,
    config: V2PaperServiceConfig,
    prior_hwm_state: FlowAdjustedHwmState,
    prior_scaling_state: CapitalScalingState | None,
    prior_net_deposits_usd: float,
    ending_equity_usd: float,
    settled_cash_usd: float,
    monthly_total_returns: Mapping[str, Iterable[float]],
    spy_daily_closes: Iterable[float],
    prior_regime_risk_on: bool,
    prices_usd: Mapping[str, float],
    current_shares: Mapping[str, int],
    quotes: Mapping[str, V2QuoteSnapshot] | None,
    spec: V2PolicySpec | None = None,
    spec_path: str | Path | None = None,
    rebalance: bool = True,
    owner_confirmed: bool = False,
    flows: Iterable[ExternalCashFlow] = (),
    splits: Iterable[CorporateActionSplit] = (),
    initial_peak_nav_s: float | None = None,
    session_ledger_navs: Sequence[float] | None = None,
    order_type: str = "market",
    fill_observations: Iterable[FillCostObservation] = (),
    cost_drift_config: ExecutionCostDriftConfig | None = None,
    nav_observations: Iterable[NavCashFlowObservation] = (),
    delegate: ExecutionPort | None = None,
    load_halt_marker: Callable[[], object] | None = None,
    load_heartbeat_observations: Callable[[], Sequence[object]] | None = None,
    load_paper_positions: Callable[[], object] | None = None,
    calendar_name: str = "NYSE",
    timezone_name: str = "America/New_York",
    now: Callable[[], datetime] | None = None,
    guarded_port: V2PreSubmitGuardedExecutionPort | None = None,
) -> V2PaperCycleExecutionResult:
    """Plan and, when enabled, submit one isolated V2 paper cycle."""

    plan = plan_v2_paper_cycle(
        config=config,
        prior_hwm_state=prior_hwm_state,
        prior_scaling_state=prior_scaling_state,
        prior_net_deposits_usd=prior_net_deposits_usd,
        ending_equity_usd=ending_equity_usd,
        settled_cash_usd=settled_cash_usd,
        monthly_total_returns=monthly_total_returns,
        spy_daily_closes=spy_daily_closes,
        prior_regime_risk_on=prior_regime_risk_on,
        prices_usd=prices_usd,
        current_shares=current_shares,
        quotes=quotes,
        spec=spec,
        spec_path=spec_path,
        rebalance=rebalance,
        owner_confirmed=owner_confirmed,
        flows=flows,
        splits=splits,
        initial_peak_nav_s=initial_peak_nav_s,
        session_ledger_navs=session_ledger_navs,
        order_type=order_type,
        fill_observations=fill_observations,
        cost_drift_config=cost_drift_config,
        nav_observations=nav_observations,
        require_frozen_spec=not config.dry_run_only or config.paper_enabled,
    )
    return _submit_planned_cycle(
        plan=plan,
        config=config,
        delegate=delegate,
        load_halt_marker=load_halt_marker,
        load_heartbeat_observations=load_heartbeat_observations,
        load_paper_positions=load_paper_positions,
        guarded_port=guarded_port,
        spec=spec,
        spec_path=spec_path,
        calendar_name=calendar_name,
        timezone_name=timezone_name,
        now=now,
    )


def _empty_execution_result(
    plan: V2PaperCyclePlan,
    *,
    session_rejected_reasons: Iterable[str] = (),
    ok: bool | None = None,
) -> V2PaperCycleExecutionResult:
    return V2PaperCycleExecutionResult(
        plan=plan,
        submitted_reports=(),
        blocked_decisions=(),
        session_rejected_reasons=tuple(session_rejected_reasons),
        orders_placed=0,
        ok=plan.ok if ok is None else ok,
    )


def _validate_reused_guarded_port(
    guarded_port: object,
    *,
    config: V2PaperServiceConfig,
    spec: V2PolicySpec | None,
    spec_path: str | Path | None,
) -> tuple[V2PreSubmitGuardedExecutionPort | None, tuple[str, ...]]:
    """Validate a caller-supplied persistent guard before it is reused.

    The port must be the HB1 guard built on top of the session guard; otherwise
    an after-hours order would bypass the session edge entirely.
    """

    if not isinstance(guarded_port, V2PreSubmitGuardedExecutionPort):
        return None, ("INVALID_GUARDED_PORT",)
    config_errors = validate_v2_paper_service_config(config)
    if config_errors:
        return None, tuple(config_errors)
    try:
        resolved_spec = resolve_v2_paper_spec(spec, spec_path=spec_path, allow_draft=False)
    except V2SpecNotFrozenError:
        return None, ("V2_SPEC_NOT_FROZEN",)
    except V2PolicySpecError:
        return None, ("V2_POLICY_SPEC_ERROR",)
    except (OSError, ValueError):
        return None, ("V2_SPEC_LOAD_FAILED",)
    try:
        expected_guard_config = config.to_pre_submit_guard_config(
            defensive_symbols=frozenset({resolved_spec.policy.cash_proxy})
        )
    except ValueError:
        return None, ("V2_PAPER_CONFIG_INVALID",)
    if guarded_port.config != expected_guard_config:
        return None, ("GUARD_PORT_CONFIG_MISMATCH",)
    if not isinstance(guarded_port.inner_port, SessionGuardedExecutionPort):
        return None, ("GUARD_PORT_MISSING_SESSION_GUARD",)
    return guarded_port, ()


@dataclass(eq=False)
class _PaperBuyReservation:
    """In-flight, submitted, or unknown-outcome buy reservation owned by a runner."""

    symbol: str
    quantity: int
    reserved_cash_usd: float
    broker_order_id: str | None = None


_TERMINAL_UNFILLED_BUY_STATUSES = frozenset(
    {"cancelled", "canceled", "expired", "rejected", "inactive", "done_for_day"}
)


def _is_definitive_unsubmitted_buy_rejection(report: object) -> bool:
    """Return True only when a report proves a buy was never submitted."""

    broker_order_id = getattr(report, "broker_order_id", None)
    if isinstance(broker_order_id, str) and broker_order_id.strip():
        return False
    status = str(getattr(report, "status", "") or "").strip().lower()
    if status not in ("rejected", "skipped"):
        return False
    filled = getattr(report, "filled_quantity", None)
    if filled is None:
        return True
    if isinstance(filled, bool):
        return False
    try:
        filled_val = float(filled)
    except (TypeError, ValueError):
        return False
    return math.isfinite(filled_val) and filled_val == 0.0


def _submit_planned_cycle(  # noqa: C901
    *,
    plan: V2PaperCyclePlan,
    config: V2PaperServiceConfig,
    delegate: ExecutionPort | None,
    load_halt_marker: Callable[[], object] | None,
    load_heartbeat_observations: Callable[[], Sequence[object]] | None,
    load_paper_positions: Callable[[], object] | None,
    guarded_port: V2PreSubmitGuardedExecutionPort | None,
    spec: V2PolicySpec | None,
    spec_path: str | Path | None,
    calendar_name: str,
    timezone_name: str,
    now: Callable[[], datetime] | None,
    buy_tracker: V2PaperExecutionRunner | None = None,
    cycle_settled_cash_usd: float | None = None,
) -> V2PaperCycleExecutionResult:
    """Submit one already-planned cycle through the persistent or fresh guard."""

    if config.dry_run_only:
        return _empty_execution_result(plan)

    port: V2PreSubmitGuardedExecutionPort | None = None
    if guarded_port is not None:
        port, rejected_reasons = _validate_reused_guarded_port(
            guarded_port,
            config=config,
            spec=spec,
            spec_path=spec_path,
        )
        if rejected_reasons:
            return _empty_execution_result(
                plan,
                session_rejected_reasons=rejected_reasons,
                ok=False,
            )

    if not plan.can_submit_orders:
        return _empty_execution_result(plan)

    if port is None:
        missing_reasons: list[str] = []
        if delegate is None:
            missing_reasons.append("MISSING_EXECUTION_PORT")
        if load_halt_marker is None:
            missing_reasons.append("MISSING_HALT_MARKER_LOADER")
        if load_heartbeat_observations is None:
            missing_reasons.append("MISSING_HEARTBEAT_LOADER")
        if missing_reasons:
            return _empty_execution_result(
                plan,
                session_rejected_reasons=missing_reasons,
                ok=False,
            )
        try:
            resolved_spec = resolve_v2_paper_spec(
                spec, spec_path=spec_path, allow_draft=False
            )
        except V2SpecNotFrozenError:
            return _empty_execution_result(
                plan,
                session_rejected_reasons=("V2_SPEC_NOT_FROZEN",),
                ok=False,
            )
        except V2PolicySpecError:
            return _empty_execution_result(
                plan,
                session_rejected_reasons=("V2_POLICY_SPEC_ERROR",),
                ok=False,
            )
        except (OSError, ValueError):
            return _empty_execution_result(
                plan,
                session_rejected_reasons=("V2_SPEC_LOAD_FAILED",),
                ok=False,
            )
        assert delegate is not None
        assert load_halt_marker is not None
        assert load_heartbeat_observations is not None
        port = build_v2_paper_execution_port(
            delegate,
            config=config,
            spec=resolved_spec,
            load_halt_marker=load_halt_marker,
            load_heartbeat_observations=load_heartbeat_observations,
            load_capital_scaling_decision=lambda: plan.scaling_decision,
            load_paper_positions=load_paper_positions,
            calendar_name=calendar_name,
            timezone_name=timezone_name,
            now=now,
        )
    assert port is not None

    submitted_reports: list[ExecutionReport] = []
    rejected_reports: list[ExecutionReport] = []
    blocked_decisions: list[V2PreSubmitDecision] = []
    session_rejected_reasons: list[str] = []
    for intent in plan.order_intents:
        buy_reservation: _PaperBuyReservation | None = None
        if buy_tracker is not None and intent.side == "buy":
            buy_reservation, buy_reject = buy_tracker._reserve_buy_intent(
                intent=intent,
                plan=plan,
                cycle_settled_cash_usd=cycle_settled_cash_usd,
            )
            if buy_reject is not None:
                session_rejected_reasons.append(buy_reject)
                break
        try:
            report = port.submit_order(intent)
        except V2PreSubmitBlocked as exc:
            if buy_tracker is not None and buy_reservation is not None:
                buy_tracker._release_buy_reservation(buy_reservation)
            blocked_decisions.append(exc.decision)
            break
        except SessionGuardRejected as exc:
            if buy_tracker is not None and buy_reservation is not None:
                buy_tracker._release_buy_reservation(buy_reservation)
            session_rejected_reasons.append(exc.reason)
            break
        status_norm = str(getattr(report, "status", "") or "").strip().lower()
        broker_order_id = str(getattr(report, "broker_order_id", "") or "").strip() or None
        if status_norm not in _ACCEPTED_ORDER_STATUSES:
            if buy_tracker is not None and buy_reservation is not None:
                if _is_definitive_unsubmitted_buy_rejection(report):
                    buy_tracker._release_buy_reservation(buy_reservation)
                else:
                    buy_tracker._attach_buy_order_id(buy_reservation, broker_order_id)
            rejected_reports.append(report)
            break
        if buy_tracker is not None and buy_reservation is not None:
            buy_tracker._attach_buy_order_id(buy_reservation, broker_order_id)
        submitted_reports.append(report)

    orders_placed = len(submitted_reports)
    ok = bool(
        plan.ok
        and not blocked_decisions
        and not session_rejected_reasons
        and not rejected_reports
        and orders_placed == len(plan.order_intents)
    )
    return V2PaperCycleExecutionResult(
        plan=plan,
        submitted_reports=tuple(submitted_reports),
        blocked_decisions=tuple(blocked_decisions),
        session_rejected_reasons=tuple(session_rejected_reasons),
        orders_placed=orders_placed,
        ok=ok,
        rejected_reports=tuple(rejected_reports),
    )


class V2PaperExecutionRunner:
    """Run consecutive paper cycles behind one persistent HB1 guard.

    The runner plans every cycle from fresh inputs but keeps the guard that owns
    the unsettled sell reservations and paper-position watermark, plus its own
    cross-cycle buy reservations and cash obligations, so a repeated call
    against an unchanged snapshot cannot oversell or duplicate buys.
    """

    def __init__(
        self,
        *,
        config: V2PaperServiceConfig,
        delegate: ExecutionPort | None = None,
        load_halt_marker: Callable[[], object] | None = None,
        load_heartbeat_observations: Callable[[], Sequence[object]] | None = None,
        load_paper_positions: Callable[[], object] | None = None,
        spec: V2PolicySpec | None = None,
        spec_path: str | Path | None = None,
        calendar_name: str = "NYSE",
        timezone_name: str = "America/New_York",
        now: Callable[[], datetime] | None = None,
    ) -> None:
        errors = validate_v2_paper_service_config(config)
        if errors:
            raise ValueError("V2_PAPER_CONFIG_INVALID: " + ", ".join(errors))

        self._config = config
        self._delegate = delegate
        self._load_halt_marker = load_halt_marker
        self._load_heartbeat_observations = load_heartbeat_observations
        self._load_paper_positions = load_paper_positions
        self._spec = spec
        self._spec_path = spec_path
        self._calendar_name = calendar_name
        self._timezone_name = timezone_name
        self._now = now
        self._latest_scaling_decision: CapitalScalingDecision | None = None
        self._resolved_spec: V2PolicySpec | None = None
        self._guarded_port: V2PreSubmitGuardedExecutionPort | None = None
        self._cycle_lock = threading.Lock()
        self._buy_lock = threading.Lock()
        self._buy_reservations: list[_PaperBuyReservation] = []
        self._buy_snapshot_watermark: datetime | None = None
        self._buy_reconciled_order_ids: set[str] = set()

        if config.dry_run_only:
            return

        missing_reasons: list[str] = []
        if delegate is None:
            missing_reasons.append("MISSING_EXECUTION_PORT")
        if load_halt_marker is None:
            missing_reasons.append("MISSING_HALT_MARKER_LOADER")
        if load_heartbeat_observations is None:
            missing_reasons.append("MISSING_HEARTBEAT_LOADER")
        if missing_reasons:
            raise ValueError(
                "V2_PAPER_RUNNER_MISSING_DEPENDENCIES: " + ", ".join(missing_reasons)
            )

        resolved_spec = resolve_v2_paper_spec(spec, spec_path=spec_path, allow_draft=False)
        self._resolved_spec = resolved_spec
        assert delegate is not None
        assert load_halt_marker is not None
        assert load_heartbeat_observations is not None
        self._guarded_port = build_v2_paper_execution_port(
            delegate,
            config=config,
            spec=resolved_spec,
            load_halt_marker=load_halt_marker,
            load_heartbeat_observations=load_heartbeat_observations,
            load_capital_scaling_decision=self._get_scaling_decision,
            load_paper_positions=load_paper_positions,
            calendar_name=calendar_name,
            timezone_name=timezone_name,
            now=now,
        )

    @property
    def guarded_port(self) -> V2PreSubmitGuardedExecutionPort | None:
        """The persistent guard shared by every active cycle, if any."""

        return self._guarded_port

    def _get_scaling_decision(self) -> CapitalScalingDecision | None:
        return self._latest_scaling_decision

    def _reconcile_buy_reservations_locked(
        self,
        *,
        settled_buy_order_ids: Iterable[str] = (),
    ) -> None:
        confirmed_settled = {
            str(order_id).strip()
            for order_id in settled_buy_order_ids
            if isinstance(order_id, str) and order_id.strip()
        }
        if not confirmed_settled:
            return
        if self._load_paper_positions is not None:
            try:
                snapshot = self._load_paper_positions()
            except Exception:
                return
            if not isinstance(snapshot, PaperPositionSnapshot):
                return
            if (
                self._buy_snapshot_watermark is not None
                and snapshot.observed_at < self._buy_snapshot_watermark
            ):
                return
            self._buy_snapshot_watermark = snapshot.observed_at
            self._buy_reconciled_order_ids.update(snapshot.reconciled_order_ids)
            confirmed_settled &= self._buy_reconciled_order_ids
        if not confirmed_settled:
            return
        self._buy_reservations = [
            reservation
            for reservation in self._buy_reservations
            if reservation.broker_order_id is None
            or reservation.broker_order_id not in confirmed_settled
        ]

    def _effective_settled_cash_for_cycle(
        self,
        settled_cash_usd: float,
        *,
        settled_buy_order_ids: Iterable[str] = (),
    ) -> float:
        with self._buy_lock:
            self._reconcile_buy_reservations_locked(
                settled_buy_order_ids=settled_buy_order_ids
            )
            reserved_cash = sum(r.reserved_cash_usd for r in self._buy_reservations)
        if not _is_non_negative_finite_number(settled_cash_usd):
            return settled_cash_usd
        return max(0.0, float(settled_cash_usd) - reserved_cash)

    def reconcile_terminal_buy_order(
        self,
        broker_order_id: str,
        *,
        terminal_status: str,
        filled_quantity: int = 0,
    ) -> bool:
        """Release unfilled cash/share obligations for a confirmed terminal buy.

        Only terminal non-working unfilled/partial statuses (``cancelled``,
        ``canceled``, ``expired``, ``rejected``, ``inactive``, ``done_for_day``)
        are accepted. Completed fills must be released via ``run_cycle`` with
        ``settled_buy_order_ids`` once the account snapshot reflects the fill.
        """

        order_id = str(broker_order_id or "").strip()
        if not order_id:
            raise ValueError("INVALID_BROKER_ORDER_ID")
        status_norm = str(terminal_status or "").strip().lower()
        if status_norm not in _TERMINAL_UNFILLED_BUY_STATUSES:
            raise ValueError(f"NON_TERMINAL_UNFILLED_BUY_STATUS: {terminal_status!r}")
        if (
            isinstance(filled_quantity, bool)
            or not isinstance(filled_quantity, int)
            or filled_quantity < 0
        ):
            raise ValueError("INVALID_FILLED_QUANTITY")

        with self._cycle_lock, self._buy_lock:
            matched = False
            updated: list[_PaperBuyReservation] = []
            for reservation in self._buy_reservations:
                if reservation.broker_order_id != order_id:
                    updated.append(reservation)
                    continue
                matched = True
                if filled_quantity == 0:
                    continue
                if filled_quantity < reservation.quantity:
                    scale = filled_quantity / reservation.quantity
                    reservation.quantity = filled_quantity
                    reservation.reserved_cash_usd *= scale
                updated.append(reservation)
            self._buy_reservations = updated
            return matched

    def _reserve_buy_intent(
        self,
        *,
        intent: OrderIntent,
        plan: V2PaperCyclePlan,
        cycle_settled_cash_usd: float | None = None,
    ) -> tuple[_PaperBuyReservation | None, str | None]:
        symbol = str(intent.symbol).strip().upper()
        intent_qty = int(round(float(intent.quantity)))
        proposal = plan.proposals.get(symbol)
        if proposal is not None:
            order_cash = (
                proposal.estimated_notional_usd + proposal.estimated_commission_usd
            )
        else:
            order_cash = float(intent.quantity) * float(intent.limit_price or 0.0)

        with self._buy_lock:
            if any(r.broker_order_id is None for r in self._buy_reservations):
                return None, "PENDING_UNKNOWN_BUY_OUTCOME"
            if cycle_settled_cash_usd is not None:
                total_reserved_cash = sum(
                    r.reserved_cash_usd for r in self._buy_reservations
                )
                if total_reserved_cash + order_cash > cycle_settled_cash_usd + 1e-9:
                    return None, "INSUFFICIENT_UNRESERVED_SETTLED_CASH"
            if any(r.symbol == symbol for r in self._buy_reservations):
                return None, "PENDING_BUY_RESERVATION_UNRECONCILED"
            reservation = _PaperBuyReservation(
                symbol=symbol,
                quantity=intent_qty,
                reserved_cash_usd=order_cash,
                broker_order_id=None,
            )
            self._buy_reservations.append(reservation)
            return reservation, None

    def _release_buy_reservation(self, reservation: _PaperBuyReservation) -> None:
        with self._buy_lock:
            self._buy_reservations = [
                item for item in self._buy_reservations if item is not reservation
            ]

    def _attach_buy_order_id(
        self,
        reservation: _PaperBuyReservation,
        broker_order_id: str | None,
    ) -> None:
        with self._buy_lock:
            reservation.broker_order_id = broker_order_id

    def run_cycle(  # noqa: C901
        self,
        *,
        prior_hwm_state: FlowAdjustedHwmState,
        prior_scaling_state: CapitalScalingState | None,
        prior_net_deposits_usd: float,
        ending_equity_usd: float,
        settled_cash_usd: float,
        monthly_total_returns: Mapping[str, Iterable[float]],
        spy_daily_closes: Iterable[float],
        prior_regime_risk_on: bool,
        prices_usd: Mapping[str, float],
        current_shares: Mapping[str, int],
        quotes: Mapping[str, V2QuoteSnapshot] | None,
        rebalance: bool = True,
        owner_confirmed: bool = False,
        flows: Iterable[ExternalCashFlow] = (),
        splits: Iterable[CorporateActionSplit] = (),
        initial_peak_nav_s: float | None = None,
        session_ledger_navs: Sequence[float] | None = None,
        order_type: str = "market",
        fill_observations: Iterable[FillCostObservation] = (),
        cost_drift_config: ExecutionCostDriftConfig | None = None,
        nav_observations: Iterable[NavCashFlowObservation] = (),
        require_frozen_spec: bool | None = None,
        settled_buy_order_ids: Iterable[str] = (),
    ) -> V2PaperCycleExecutionResult:
        """Plan one cycle, refresh the guard decision, then submit it."""

        with self._cycle_lock:
            plan_spec = (
                self._resolved_spec if self._resolved_spec is not None else self._spec
            )
            plan_spec_path = (
                None if self._resolved_spec is not None else self._spec_path
            )
            effective_settled_cash = (
                settled_cash_usd
                if self._config.dry_run_only
                else self._effective_settled_cash_for_cycle(
                    settled_cash_usd,
                    settled_buy_order_ids=settled_buy_order_ids,
                )
            )
            plan = plan_v2_paper_cycle(
                config=self._config,
                prior_hwm_state=prior_hwm_state,
                prior_scaling_state=prior_scaling_state,
                prior_net_deposits_usd=prior_net_deposits_usd,
                ending_equity_usd=ending_equity_usd,
                settled_cash_usd=effective_settled_cash,
                monthly_total_returns=monthly_total_returns,
                spy_daily_closes=spy_daily_closes,
                prior_regime_risk_on=prior_regime_risk_on,
                prices_usd=prices_usd,
                current_shares=current_shares,
                quotes=quotes,
                spec=plan_spec,
                spec_path=plan_spec_path,
                rebalance=rebalance,
                owner_confirmed=owner_confirmed,
                flows=flows,
                splits=splits,
                initial_peak_nav_s=initial_peak_nav_s,
                session_ledger_navs=session_ledger_navs,
                order_type=order_type,
                fill_observations=fill_observations,
                cost_drift_config=cost_drift_config,
                nav_observations=nav_observations,
                require_frozen_spec=require_frozen_spec,
            )
            self._latest_scaling_decision = plan.scaling_decision
            return _submit_planned_cycle(
                plan=plan,
                config=self._config,
                delegate=self._delegate,
                load_halt_marker=self._load_halt_marker,
                load_heartbeat_observations=self._load_heartbeat_observations,
                load_paper_positions=self._load_paper_positions,
                guarded_port=self._guarded_port,
                spec=self._resolved_spec,
                spec_path=None if self._resolved_spec is not None else self._spec_path,
                calendar_name=self._calendar_name,
                timezone_name=self._timezone_name,
                now=self._now,
                buy_tracker=None if self._config.dry_run_only else self,
                cycle_settled_cash_usd=(
                    None
                    if self._config.dry_run_only
                    or not _is_non_negative_finite_number(settled_cash_usd)
                    else float(settled_cash_usd)
                ),
            )


__all__ = (
    "V2PaperCycleExecutionResult",
    "V2PaperCyclePlan",
    "V2PaperExecutionRunner",
    "V2PaperOrderProposal",
    "V2PaperServiceConfig",
    "V2QuoteSnapshot",
    "build_v2_paper_execution_port",
    "build_v2_simplified_target_weights",
    "compute_whole_share_deviation_pp",
    "evaluate_v2_spread_collar",
    "execute_v2_paper_cycle",
    "plan_v2_paper_cycle",
    "resolve_v2_paper_spec",
    "validate_v2_paper_service_config",
)
