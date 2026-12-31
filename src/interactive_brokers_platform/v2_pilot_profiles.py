"""IBKR profile admission and loading for startup validation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from quant_strategies import (
    get_platform_runtime_adapter,
    get_runtime_enabled_profiles,
    get_strategy_catalog,
)

from quant_platform_kit.common.platform_runner.loader import (
    load_strategy_definition as _qpk_load_definition,
    load_strategy_entrypoint_for_profile as _qpk_load_entrypoint,
)
from quant_platform_kit.common.strategy_contracts import (
    StrategyEntrypoint,
    StrategyRuntimeAdapter,
)

from quant_platform_kit.common.strategies import (
    PlatformCapabilityMatrix,
    PlatformStrategyPolicy,
    StrategyDefinition,
    US_EQUITY_DOMAIN,
    derive_enabled_profiles_for_platform,
    get_catalog_strategy_metadata,
    resolve_platform_strategy_definition,
)

DEFAULT_CASH_RESERVE_RATIO = 0.0
DEFAULT_REBALANCE_THRESHOLD_RATIO = 0.02
_FEATURE_SNAPSHOT_INPUT = "feature_snapshot"
IBKR_PLATFORM = "ibkr"

PLATFORM_SUPPORTED_DOMAINS: dict[str, frozenset[str]] = {
    IBKR_PLATFORM: frozenset({US_EQUITY_DOMAIN}),
}

STRATEGY_CATALOG = get_strategy_catalog()
IBKR_ROLLOUT_ALLOWLIST = get_runtime_enabled_profiles()
PLATFORM_CAPABILITY_MATRIX = PlatformCapabilityMatrix(
    platform_id=IBKR_PLATFORM,
    supported_domains=PLATFORM_SUPPORTED_DOMAINS[IBKR_PLATFORM],
    supported_target_modes=frozenset({"weight", "value"}),
    supported_inputs=frozenset(
        {"market_history", "benchmark_history", "feature_snapshot", "derived_indicators",
         "portfolio_snapshot", "russell_snapshot", "current_holdings", "market_data"}
    ),
    supported_capabilities=frozenset({"broker_client"}),
)
IBKR_ENABLED_PROFILES = derive_enabled_profiles_for_platform(
    STRATEGY_CATALOG,
    capability_matrix=PLATFORM_CAPABILITY_MATRIX,
    runtime_adapter_loader=lambda profile: get_platform_runtime_adapter(
        profile,
        platform_id=IBKR_PLATFORM,
    ),
    rollout_allowlist=IBKR_ROLLOUT_ALLOWLIST,
)
PLATFORM_POLICY = PlatformStrategyPolicy(
    platform_id=IBKR_PLATFORM,
    supported_domains=PLATFORM_SUPPORTED_DOMAINS[IBKR_PLATFORM],
    enabled_profiles=IBKR_ENABLED_PROFILES,
    default_profile="",
    rollback_profile="",
    require_explicit_profile=True,
)


def resolve_strategy_definition(
    raw_value: str | None,
    *,
    platform_id: str,
) -> StrategyDefinition:
    return resolve_platform_strategy_definition(
        raw_value,
        platform_id=platform_id,
        strategy_catalog=STRATEGY_CATALOG,
        policy=PLATFORM_POLICY,
    )


def resolve_strategy_metadata(
    raw_value: str | None,
    *,
    platform_id: str,
):
    definition = resolve_strategy_definition(raw_value, platform_id=platform_id)
    return get_catalog_strategy_metadata(STRATEGY_CATALOG, definition.profile)


def load_strategy_definition(raw_profile: str | None) -> StrategyDefinition:
    # Delegates to shared QPK loader — kept as thin wrapper for import compatibility.
    return _qpk_load_definition(
        raw_profile,
        platform_id=IBKR_PLATFORM,
        strategy_catalog=STRATEGY_CATALOG,
        policy=PLATFORM_POLICY,
    )


def load_strategy_entrypoint_for_profile(raw_profile: str | None) -> StrategyEntrypoint:
    runtime_adapter = load_strategy_runtime_adapter_for_profile(raw_profile)
    return _qpk_load_entrypoint(
        raw_profile,
        platform_id=IBKR_PLATFORM,
        strategy_catalog=STRATEGY_CATALOG,
        policy=PLATFORM_POLICY,
        runtime_adapter=runtime_adapter,
    )


def load_strategy_runtime_adapter_for_profile(raw_profile: str | None) -> StrategyRuntimeAdapter:
    definition = load_strategy_definition(raw_profile)
    return get_platform_runtime_adapter(
        definition.profile,
        platform_id=IBKR_PLATFORM,
    )


def load_russell_regime_configuration(config_path: str | None) -> dict[str, Any]:
    """Read independent platform evidence, never synthesize it from a signal."""
    if not config_path:
        return {}
    try:
        config = json.loads(Path(config_path).read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError
        expected = config.get("market_regime_control_expected")
        if "market_regime_control_expected" in config:
            required = ("plugin", "schema_version", "as_of", "valid_until", "payload_sha256")
            if not isinstance(expected, dict) or any(
                not isinstance(expected.get(key), str) or not expected[key] for key in required
            ):
                raise ValueError
        # UES owns semantic validation, dates, expiry and exact payload digest.
        return {key: config[key] for key in ("market_regime_control_expected", "market_regime_control")
                if key in config}
    except (OSError, ValueError, TypeError):
        raise ValueError("Invalid Russell regime configuration") from None


def regime_overrides(runtime_settings) -> dict[str, Any]:
    # Validate platform evidence before the legacy parameter loader can log errors.
    overrides: dict[str, Any] = {}
    if runtime_settings.strategy_profile == "russell_top50_leader_rotation":
        evidence = load_russell_regime_configuration(runtime_settings.strategy_config_path)
        if "market_regime_control_expected" in evidence:
            overrides["market_regime_control_expected"] = evidence["market_regime_control_expected"]
    return overrides


def load_runtime_parameters(runtime_adapter, runtime_settings, logger) -> dict[str, Any]:
    runtime_loader = runtime_adapter.runtime_parameter_loader
    if not callable(runtime_loader):
        return {}
    return dict(
        runtime_loader(
            config_path=runtime_settings.strategy_config_path,
            logger=logger,
        )
        or {}
    )


def resolve_profile_config(entrypoint, runtime_settings, runtime_overrides, load_parameters):
    runtime_config: dict[str, Any] = {}
    if (
        _FEATURE_SNAPSHOT_INPUT in frozenset(entrypoint.manifest.required_inputs)
        or runtime_settings.strategy_config_path
    ):
        runtime_config = load_parameters()
    runtime_config.update(runtime_overrides)

    merged_runtime_config = dict(entrypoint.manifest.default_config)
    merged_runtime_config.update(runtime_config)
    strategy_cash_reserve_ratio = float(
        merged_runtime_config.get(
            "execution_cash_reserve_ratio",
            DEFAULT_CASH_RESERVE_RATIO,
        )
    )
    strategy_rebalance_threshold_ratio = float(
        merged_runtime_config.get(
            "execution_rebalance_threshold_ratio",
            merged_runtime_config.get(
                "rebalance_threshold_ratio",
                DEFAULT_REBALANCE_THRESHOLD_RATIO,
            ),
        )
    )
    platform_cash_reserve_ratio = runtime_settings.reserved_cash_ratio
    if platform_cash_reserve_ratio is not None:
        strategy_cash_reserve_ratio = max(
            strategy_cash_reserve_ratio,
            float(platform_cash_reserve_ratio),
        )
    return runtime_config, merged_runtime_config, strategy_cash_reserve_ratio, strategy_rebalance_threshold_ratio


def strategy_lists_and_period(config):
    return (
        list(config.get('ranking_pool', ())),
        list(config.get('canary_assets', ())),
        int(config.get('sma_period', 200)),
    )


def validate_profile_settings(settings):
    """Check profile admission, evidence and numeric settings at service startup."""
    definition = load_strategy_definition(settings.strategy_profile)
    entrypoint = load_strategy_entrypoint_for_profile(definition.profile)
    adapter = load_strategy_runtime_adapter_for_profile(definition.profile)

    def load_parameters():
        return load_runtime_parameters(adapter, settings, lambda message: print(message, flush=True))

    _, config, _, _ = resolve_profile_config(
        entrypoint, settings, regime_overrides(settings), load_parameters,
    )
    strategy_lists_and_period(config)
