from __future__ import annotations

from quant_strategies.runtime_adapters import describe_platform_runtime_requirements
from quant_platform_kit.common.strategies import (
    US_EQUITY_DOMAIN,
    build_platform_profile_matrix,
    build_platform_profile_status_matrix,
    derive_eligible_profiles_for_platform,
    get_enabled_profiles_for_platform,
)

from .v2_pilot_profiles import (
    IBKR_ENABLED_PROFILES,
    IBKR_PLATFORM,
    IBKR_ROLLOUT_ALLOWLIST,
    PLATFORM_CAPABILITY_MATRIX,
    PLATFORM_POLICY,
    PLATFORM_SUPPORTED_DOMAINS,
    STRATEGY_CATALOG,
    get_platform_runtime_adapter,
    resolve_strategy_definition,
    resolve_strategy_metadata,
)

_STRUCTURALLY_ELIGIBLE_STRATEGY_PROFILES = derive_eligible_profiles_for_platform(
    STRATEGY_CATALOG,
    capability_matrix=PLATFORM_CAPABILITY_MATRIX,
    runtime_adapter_loader=lambda profile: get_platform_runtime_adapter(
        profile,
        platform_id=IBKR_PLATFORM,
    ),
)
ELIGIBLE_STRATEGY_PROFILES = _STRUCTURALLY_ELIGIBLE_STRATEGY_PROFILES & IBKR_ROLLOUT_ALLOWLIST

SUPPORTED_STRATEGY_PROFILES = IBKR_ENABLED_PROFILES
_SELECTION_ROLE_FIELDS = frozenset({"is_default", "is_rollback"})


def _without_selection_role_fields(row: dict[str, object]) -> dict[str, object]:
    return {key: value for key, value in row.items() if key not in _SELECTION_ROLE_FIELDS}


def get_eligible_profiles_for_platform(platform_id: str) -> frozenset[str]:
    if platform_id != IBKR_PLATFORM:
        return frozenset()
    return ELIGIBLE_STRATEGY_PROFILES


def get_supported_profiles_for_platform(platform_id: str) -> frozenset[str]:
    return get_enabled_profiles_for_platform(platform_id, policy=PLATFORM_POLICY)


def get_platform_profile_matrix() -> list[dict[str, object]]:
    return [
        _without_selection_role_fields(row)
        for row in build_platform_profile_matrix(STRATEGY_CATALOG, policy=PLATFORM_POLICY)
    ]


def get_platform_profile_status_matrix() -> list[dict[str, object]]:
    return [
        _without_selection_role_fields(row)
        for row in build_platform_profile_status_matrix(
            STRATEGY_CATALOG,
            policy=PLATFORM_POLICY,
            eligible_profiles=ELIGIBLE_STRATEGY_PROFILES,
        )
    ]
