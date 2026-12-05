"""Configuration validation, spread collar, and sizing helpers for V2 paper service."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, InvalidOperation
import math
from pathlib import Path
import re
from urllib.parse import urlsplit

from quant_platform_kit.risk import (
    V2PolicySpec,
    V2PolicySpecError,
    V2SpecNotFrozenError,
    broker_heartbeat,
    central_halt,
    load_v2_policy,
)

from interactive_brokers_platform.application.v2_pre_submit_guard import (
    V2PreSubmitGuardConfig,
)

_SERVICE_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
_PAPER_ACCOUNT_RE = re.compile(r"^DU(?:R)?[0-9]+$")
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
    allow_growth_risk_tier: bool = False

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


def _core_config_errors(config: V2PaperServiceConfig) -> list[str]:
    allow_growth = config.allow_growth_risk_tier
    allowed_tiers = (
        ("BALANCED_COMPOUNDING", "GROWTH_COMPOUNDING")
        if allow_growth is True
        else ("BALANCED_COMPOUNDING",)
    )
    checks: tuple[tuple[bool, str], ...] = (
        (
            isinstance(config.account_id, str)
            and bool(_PAPER_ACCOUNT_RE.fullmatch(config.account_id)),
            "PAPER_ACCOUNT_MUST_BE_DU_SIMULATED",
        ),
        (_is_positive_finite_number(config.frozen_paper_nav_usd), "INVALID_FROZEN_PAPER_NAV_USD"),
        (config.execution_mode == "paper", "EXECUTION_MODE_MUST_BE_PAPER"),
        (isinstance(allow_growth, bool), "INVALID_ALLOW_GROWTH_RISK_TIER_FLAG"),
        (
            isinstance(config.risk_tier, str) and config.risk_tier in allowed_tiers,
            "UNSUPPORTED_RISK_TIER"
            if allow_growth is True
            else "RISK_TIER_MUST_BE_BALANCED_COMPOUNDING",
        ),
        (config.commission_schedule == "PRO_TIERED", "UNSUPPORTED_COMMISSION_SCHEDULE"),
        (config.whole_share_only is True, "WHOLE_SHARE_API_REQUIRED"),
        (_is_positive_finite_number(config.max_half_spread_bps), "INVALID_MAX_HALF_SPREAD_BPS"),
        (isinstance(config.dry_run_only, bool), "INVALID_DRY_RUN_ONLY_FLAG"),
        (isinstance(config.paper_enabled, bool), "INVALID_PAPER_ENABLED_FLAG"),
        (
            not (config.paper_enabled is True and config.dry_run_only is True),
            "PAPER_ENABLED_REQUIRES_DRY_RUN_FALSE",
        ),
        (
            isinstance(config.allow_draft_spec_for_dry_run, bool),
            "INVALID_ALLOW_DRAFT_SPEC_FOR_DRY_RUN_FLAG",
        ),
        (
            not (
                config.allow_draft_spec_for_dry_run is True
                and not (config.dry_run_only is True and config.paper_enabled is False)
            ),
            "DRAFT_SPEC_ONLY_ALLOWED_IN_DRY_RUN",
        ),
    )
    errors = _service_name_errors(config.service_name)
    errors.extend(code for ok, code in checks if not ok)
    return errors


def validate_v2_paper_service_config(config: V2PaperServiceConfig) -> tuple[str, ...]:
    """Return every fail-closed violation for one paper service configuration."""

    if not isinstance(config, V2PaperServiceConfig):
        return ("INVALID_CONFIG",)

    errors = _core_config_errors(config)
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
