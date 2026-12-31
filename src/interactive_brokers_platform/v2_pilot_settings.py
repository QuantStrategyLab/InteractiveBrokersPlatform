"""Account, target and environment checks shared by both HTTP entry points."""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Callable

from quant_platform_kit.cloud import get_secret_store
from quant_platform_kit.common.runtime_config import (
    StrategyRuntimePathSettings,
    first_non_empty,
    resolve_cash_only_execution_env,
    resolve_dry_run_env,
    resolve_float_env,
    resolve_optional_bool_env,
    resolve_optional_dca_mode_env,
    resolve_optional_ibit_zscore_exit_mode_env,
    resolve_optional_positive_float_env,
    resolve_optional_symbol_env,
    resolve_strategy_runtime_path_settings,
)
from quant_platform_kit.common.runtime_target import (
    resolve_runtime_target_from_env,
)
from quant_platform_kit.common.live_continuity import runtime_target_permits_standard_execution
from quant_platform_kit.common.broker_costs import (
    BrokerCostProfile,
    minimum_economic_order_notional_usd,
)
from .v2_pilot_profiles import (
    IBKR_PLATFORM,
    STRATEGY_CATALOG,
    resolve_strategy_definition,
    resolve_strategy_metadata,
)

DEFAULT_RESERVED_CASH_FLOOR_USD = 0.0
DEFAULT_SAFE_HAVEN_CASH_SUBSTITUTE_THRESHOLD_USD = 1000.0
DEFAULT_IBKR_MIN_ORDER_FEE_USD = 0.35
DEFAULT_IBKR_MAX_FIXED_FEE_BPS = 50.0
DEFAULT_IBKR_MIN_ORDER_NOTIONAL_USD = minimum_economic_order_notional_usd(
    BrokerCostProfile(
        minimum_order_fee_usd=DEFAULT_IBKR_MIN_ORDER_FEE_USD,
        max_fixed_fee_bps=DEFAULT_IBKR_MAX_FIXED_FEE_BPS,
    )
)
EXECUTION_BACKEND_GATEWAY = "gateway"
EXECUTION_BACKEND_QUANTCONNECT = "quantconnect"
SUPPORTED_EXECUTION_BACKENDS = frozenset(
    {
        EXECUTION_BACKEND_GATEWAY,
        EXECUTION_BACKEND_QUANTCONNECT,
    }
)


@dataclass(frozen=True)
class AccountGroupConfig:
    execution_backend: str | None = None
    ib_gateway_instance_name: str | None = None
    ib_gateway_project_id: str | None = None
    ib_gateway_zone: str | None = None
    ib_gateway_mode: str | None = None
    ib_gateway_port: int | None = None
    ib_gateway_ip_mode: str | None = None
    ib_client_id: int | None = None
    service_name: str | None = None
    account_ids: tuple[str, ...] = ()
    quantconnect_project_id: int | None = None
    quantconnect_node_id: str | None = None
    quantconnect_compile_id: str | None = None
    quantconnect_version_id: str | None = None
    quantconnect_credentials_secret_name: str | None = None
    quantconnect_brokerage_secret_name: str | None = None


def _load_trusted_runtime_risk_policy() -> Mapping[str, Any] | None:
    """Read risk limits only from the deployment runtime target JSON."""
    raw_target = os.getenv("RUNTIME_TARGET_JSON") or os.getenv("QSL_RUNTIME_TARGET_JSON")
    if raw_target is None or not str(raw_target).strip():
        return None
    try:
        payload = json.loads(raw_target)
    except (TypeError, ValueError) as exc:
        raise EnvironmentError("RUNTIME_TARGET_JSON must be valid JSON") from exc
    if not isinstance(payload, dict):
        raise EnvironmentError("RUNTIME_TARGET_JSON must decode to an object")
    policy = payload.get("runtime_risk_limits")
    if policy is None:
        return None
    if not isinstance(policy, dict):
        raise EnvironmentError("RUNTIME_TARGET_JSON.runtime_risk_limits must be an object")
    return dict(policy)


def resolve_non_negative_float_env(name: str, *, default: float) -> float:
    value = resolve_float_env(os.environ, name, default=default)
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite, got {value}")
    if value < 0.0:
        raise ValueError(f"{name} must be non-negative, got {value}")
    return float(value)


def resolve_optional_non_negative_float_env(name: str) -> float | None:
    raw_value = os.getenv(name)
    if raw_value is None or str(raw_value).strip() == "":
        return None
    return resolve_non_negative_float_env(name, default=0.0)


def resolve_optional_bool_env_value(name: str) -> bool | None:
    raw_value = os.getenv(f"QSL_{name}") or os.getenv(name)
    if raw_value is None or str(raw_value).strip() == "":
        return None
    return resolve_optional_bool_env(name)


def resolve_optional_ratio_env(name: str, default: float | None = None) -> float | None:
    raw_value = os.getenv(f"QSL_{name}") or os.getenv(name)
    if raw_value is None or str(raw_value).strip() == "":
        return default
    value = float(raw_value)
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite, got {value}")
    if not 0.0 <= value <= 1.0:
        raise ValueError(f"{name} must be in [0,1], got {value}")
    return value


def resolve_runtime_target_enabled_env() -> bool:
    return resolve_optional_bool_env("RUNTIME_TARGET_ENABLED", default=False)


def resolve_account_group(raw_value: str | None) -> str:
    value = (raw_value or "").strip()
    if not value:
        raise EnvironmentError("ACCOUNT_GROUP is required")
    return value


def load_account_group_config(
    *,
    project_id: str | None,
    account_group: str,
    raw_json: str | None,
    secret_name: str | None,
    secret_client_factory: Callable[[], Any] | None = None,
) -> AccountGroupConfig:
    payload = None
    if secret_name:
        if not project_id:
            raise EnvironmentError(
                "GOOGLE_CLOUD_PROJECT is required when IB_ACCOUNT_GROUP_CONFIG_SECRET_NAME is set"
            )
        payload = load_secret_payload(
            project_id,
            secret_name,
            secret_client_factory=secret_client_factory,
        )
    elif raw_json:
        payload = raw_json

    if not payload:
        raise EnvironmentError(
            "IB_ACCOUNT_GROUP_CONFIG_SECRET_NAME or IB_ACCOUNT_GROUP_CONFIG_JSON is required"
        )

    configs = parse_account_group_configs(payload)
    if account_group not in configs:
        available = ", ".join(sorted(configs))
        raise ValueError(
            f"ACCOUNT_GROUP={account_group!r} not found in account-group config; available groups: {available}"
        )
    return configs[account_group]


def parse_account_group_configs(payload: str) -> dict[str, AccountGroupConfig]:
    raw_data = json.loads(payload)
    groups = raw_data.get("groups", raw_data) if isinstance(raw_data, dict) else None
    if not isinstance(groups, dict):
        raise ValueError("IB account-group config must be a JSON object or {\"groups\": {...}}")

    parsed: dict[str, AccountGroupConfig] = {}
    for group_name, group_payload in groups.items():
        if not isinstance(group_payload, dict):
            raise ValueError(f"Account group {group_name!r} must be a JSON object")
        parsed[str(group_name)] = AccountGroupConfig(
            execution_backend=normalize_optional_string(group_payload.get("execution_backend")),
            ib_gateway_instance_name=normalize_optional_string(group_payload.get("ib_gateway_instance_name")),
            ib_gateway_project_id=normalize_optional_string(group_payload.get("ib_gateway_project_id")),
            ib_gateway_zone=normalize_optional_string(group_payload.get("ib_gateway_zone")),
            ib_gateway_mode=normalize_optional_string(group_payload.get("ib_gateway_mode")),
            ib_gateway_port=parse_optional_int(group_payload.get("ib_gateway_port")),
            ib_gateway_ip_mode=normalize_optional_string(group_payload.get("ib_gateway_ip_mode")),
            ib_client_id=parse_optional_int(group_payload.get("ib_client_id")),
            service_name=normalize_optional_string(group_payload.get("service_name")),
            account_ids=parse_account_ids(group_payload.get("account_ids")),
            quantconnect_project_id=parse_optional_int(group_payload.get("quantconnect_project_id")),
            quantconnect_node_id=normalize_optional_string(group_payload.get("quantconnect_node_id")),
            quantconnect_compile_id=normalize_optional_string(group_payload.get("quantconnect_compile_id")),
            quantconnect_version_id=normalize_optional_string(group_payload.get("quantconnect_version_id")),
            quantconnect_credentials_secret_name=normalize_optional_string(
                group_payload.get("quantconnect_credentials_secret_name")
            ),
            quantconnect_brokerage_secret_name=normalize_optional_string(
                group_payload.get("quantconnect_brokerage_secret_name")
            ),
        )
    return parsed


def load_secret_payload(
    project_id: str,
    secret_name: str,
    *,
    secret_client_factory: Callable[[], Any] | None = None,
) -> str:
    if secret_client_factory is not None:
        client = secret_client_factory()
        name = f"projects/{project_id}/secrets/{secret_name}/versions/latest"
        response = client.access_secret_version(request={"name": name})
        return response.payload.data.decode("utf-8")
    return get_secret_store().get_secret(secret_name, project_id=project_id)


def parse_account_ids(raw_value: Any) -> tuple[str, ...]:
    if raw_value is None:
        return ()
    if not isinstance(raw_value, (list, tuple)):
        raise ValueError("account_ids must be a JSON array of strings")
    parsed = []
    for item in raw_value:
        value = normalize_optional_string(item)
        if value is None:
            continue
        parsed.append(value)
    return tuple(parsed)


def parse_optional_int(raw_value: Any) -> int | None:
    if raw_value is None or raw_value == "":
        return None
    return int(raw_value)


def normalize_optional_string(raw_value: Any) -> str | None:
    if raw_value is None:
        return None
    value = str(raw_value).strip()
    return value or None


def require_group_string(
    raw_value: str | None,
    *,
    field_name: str,
    account_group: str,
) -> str:
    value = normalize_optional_string(raw_value)
    if value is None:
        raise EnvironmentError(
            f"Account group {account_group!r} requires {field_name}"
        )
    return value


def require_group_int(
    raw_value: int | None,
    *,
    field_name: str,
    account_group: str,
) -> int:
    if raw_value is None:
        raise EnvironmentError(
            f"Account group {account_group!r} requires {field_name}"
        )
    return int(raw_value)


def resolve_execution_backend(raw_value: str | None) -> str:
    backend = (raw_value or EXECUTION_BACKEND_GATEWAY).strip().lower()
    if backend in SUPPORTED_EXECUTION_BACKENDS:
        return backend
    supported = ", ".join(sorted(SUPPORTED_EXECUTION_BACKENDS))
    raise EnvironmentError(f"IBKR_EXECUTION_BACKEND must be one of: {supported}")


def resolve_ib_gateway_mode(raw_value: str | None) -> str:
    mode = (raw_value or "").strip().lower()
    if not mode:
        raise EnvironmentError("IB_GATEWAY_MODE is required and must be either 'live' or 'paper'")
    if mode in {"live", "paper"}:
        return mode
    raise EnvironmentError("IB_GATEWAY_MODE must be either 'live' or 'paper'")


def resolve_ib_gateway_port(raw_value: Any, *, gateway_mode: str) -> int:
    if raw_value is None or raw_value == "":
        return 4002 if gateway_mode == "paper" else 4001
    try:
        port = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise EnvironmentError("ib_gateway_port must be an integer between 1 and 65535") from exc
    if port < 1 or port > 65535:
        raise EnvironmentError("ib_gateway_port must be an integer between 1 and 65535")
    return port


def resolve_ib_gateway_ip_mode(
    raw_value: str | None,
    *,
    logger: Callable[[str], None] = print,
) -> str:
    mode = (raw_value or "internal").strip().lower()
    if mode in {"internal", "external"}:
        return mode
    logger(f"Invalid IB_GATEWAY_IP_MODE={mode!r}, defaulting to internal")
    return "internal"


def _gateway_settings(
    group_config: AccountGroupConfig, account_group: str, logger: Callable[[str], None],
) -> dict[str, Any]:
    execution_backend = resolve_execution_backend(
        first_non_empty(
            group_config.execution_backend,
            os.getenv("IBKR_EXECUTION_BACKEND"),
        )
    )
    if execution_backend == EXECUTION_BACKEND_GATEWAY:
        instance_name = require_group_string(
            group_config.ib_gateway_instance_name,
            field_name="ib_gateway_instance_name",
            account_group=account_group,
        )

        ib_gateway_mode = resolve_ib_gateway_mode(
            require_group_string(
                group_config.ib_gateway_mode,
                field_name="ib_gateway_mode",
                account_group=account_group,
            )
        )
        ib_gateway_port = resolve_ib_gateway_port(
            (
                group_config.ib_gateway_port
                if group_config.ib_gateway_port is not None
                else parse_optional_int(os.getenv("IB_GATEWAY_PORT"))
            ),
            gateway_mode=ib_gateway_mode,
        )
        ib_client_id = require_group_int(
            group_config.ib_client_id,
            field_name="ib_client_id",
            account_group=account_group,
        )
    else:
        instance_name = first_non_empty(group_config.ib_gateway_instance_name) or ""
        ib_gateway_mode = resolve_ib_gateway_mode(
            first_non_empty(group_config.ib_gateway_mode, os.getenv("IB_GATEWAY_MODE"), "live")
        )
        ib_gateway_port = (
            group_config.ib_gateway_port
            if group_config.ib_gateway_port is not None
            else parse_optional_int(os.getenv("IB_GATEWAY_PORT")) or 0
        )
        ib_client_id = group_config.ib_client_id or 0

    return dict(
        execution_backend=execution_backend,
        ib_gateway_instance_name=instance_name,
        ib_gateway_project_id=group_config.ib_gateway_project_id,
        ib_gateway_zone=first_non_empty(
            group_config.ib_gateway_zone,
            os.getenv("IB_GATEWAY_ZONE", "").strip(),
        )
        or "",
        ib_gateway_mode=ib_gateway_mode,
        ib_gateway_port=ib_gateway_port,
        ib_gateway_ip_mode=resolve_ib_gateway_ip_mode(
            first_non_empty(group_config.ib_gateway_ip_mode, os.getenv("IB_GATEWAY_IP_MODE")),
            logger=logger,
        ),
        ib_client_id=ib_client_id,
    )


def _execution_settings() -> dict[str, Any]:
    return dict(
        min_order_notional=resolve_float_env(
            os.environ,
            "IBKR_MIN_ORDER_NOTIONAL_USD",
            default=DEFAULT_IBKR_MIN_ORDER_NOTIONAL_USD,
        ),
        reserved_cash_floor_usd=resolve_non_negative_float_env(
            "IBKR_MIN_RESERVED_CASH_USD",
            default=DEFAULT_RESERVED_CASH_FLOOR_USD,
        ),
        reserved_cash_ratio=resolve_optional_ratio_env("IBKR_RESERVED_CASH_RATIO"),
        safe_haven_cash_substitute_threshold_usd=max(
            0.0,
            resolve_float_env(
                os.environ,
                "IBKR_SAFE_HAVEN_CASH_SUBSTITUTE_THRESHOLD_USD",
                default=DEFAULT_SAFE_HAVEN_CASH_SUBSTITUTE_THRESHOLD_USD,
            ),
        ),
        cash_only_execution=resolve_cash_only_execution_env(
            os.environ,
            platform_env_prefix="IBKR",
        ),
        income_layer_enabled=resolve_optional_bool_env_value("INCOME_LAYER_ENABLED"),
        income_layer_start_usd=resolve_optional_non_negative_float_env("INCOME_LAYER_START_USD"),
        income_layer_max_ratio=resolve_optional_ratio_env("INCOME_LAYER_MAX_RATIO"),
        dca_mode=resolve_optional_dca_mode_env("DCA_MODE"),
        dca_base_investment_usd=resolve_optional_positive_float_env("DCA_BASE_INVESTMENT_USD"),
        ibit_zscore_exit_enabled=resolve_optional_bool_env_value("IBIT_ZSCORE_EXIT_ENABLED"),
        ibit_zscore_exit_mode=resolve_optional_ibit_zscore_exit_mode_env("IBIT_ZSCORE_EXIT_MODE"),
        ibit_zscore_exit_parking_symbol=resolve_optional_symbol_env("IBIT_ZSCORE_EXIT_PARKING_SYMBOL"),
        ibit_zscore_exit_risk_reduced_exposure=resolve_optional_ratio_env(
            "IBIT_ZSCORE_EXIT_RISK_REDUCED_EXPOSURE"
        ),
        ibit_zscore_exit_risk_off_exposure=resolve_optional_ratio_env(
            "IBIT_ZSCORE_EXIT_RISK_OFF_EXPOSURE"
        ),
        ibit_zscore_exit_allow_outside_execution_window=resolve_optional_bool_env_value(
            "IBIT_ZSCORE_EXIT_ALLOW_OUTSIDE_EXECUTION_WINDOW"
        ),
    )


def load_startup_settings(
    *,
    project_id_resolver: Callable[[], str | None],
    logger: Callable[[str], None] = print,
    secret_client_factory: Callable[[], Any] | None = None,
) -> tuple[dict[str, Any], AccountGroupConfig, StrategyRuntimePathSettings]:
    """Parse the service binding and every setting that can reject startup."""
    project_id = project_id_resolver()
    account_group = resolve_account_group(os.getenv("ACCOUNT_GROUP"))
    group_config = load_account_group_config(
        project_id=project_id,
        account_group=account_group,
        raw_json=os.getenv("IB_ACCOUNT_GROUP_CONFIG_JSON"),
        secret_name=os.getenv("IB_ACCOUNT_GROUP_CONFIG_SECRET_NAME"),
        secret_client_factory=secret_client_factory,
    )
    runtime_target = resolve_runtime_target_from_env(env=os.environ, expected_platform_id=IBKR_PLATFORM)
    trusted_runtime_risk_policy = _load_trusted_runtime_risk_policy()
    strategy_definition = resolve_strategy_definition(
        runtime_target.strategy_profile,
        platform_id=IBKR_PLATFORM,
    )
    strategy_metadata = resolve_strategy_metadata(
        strategy_definition.profile,
        platform_id=IBKR_PLATFORM,
    )
    runtime_paths = resolve_strategy_runtime_path_settings(
        strategy_catalog=STRATEGY_CATALOG,
        strategy_definition=strategy_definition,
        strategy_metadata=strategy_metadata,
        platform_env_prefix="IBKR",
        env=os.environ,
        repo_root=Path(__file__).resolve().parents[2],
        include_reconciliation_output=True,
    )

    settings = dict(
        project_id=project_id,
        **_gateway_settings(group_config, account_group, logger),
        strategy_profile=runtime_paths.strategy_profile,
        strategy_config_path=runtime_paths.strategy_config_path,
        dry_run_only=resolve_dry_run_env(os.environ, "IBKR_DRY_RUN_ONLY"),
        feature_snapshot_fallback_max_stale_days=parse_optional_int(
            first_non_empty(
                os.getenv("IBKR_FEATURE_SNAPSHOT_MAX_STALE_DAYS"),
                os.getenv("IBKR_FEATURE_SNAPSHOT_FALLBACK_MAX_STALE_DAYS"),
                os.getenv("FEATURE_SNAPSHOT_MAX_STALE_DAYS"),
                os.getenv("FEATURE_SNAPSHOT_FALLBACK_MAX_STALE_DAYS"),
            )
        ),
        runtime_target_enabled=(
            resolve_runtime_target_enabled_env()
            and runtime_target_permits_standard_execution(runtime_target)
        ),
        **_execution_settings(),
        market_signal_max_stale_days=parse_optional_int(
            first_non_empty(
                os.getenv("IBKR_MARKET_SIGNAL_MAX_STALE_DAYS"),
                os.getenv("IBKR_MARKET_SIGNAL_FALLBACK_MAX_STALE_DAYS"),
                os.getenv("MARKET_SIGNAL_MAX_STALE_DAYS"),
                os.getenv("MARKET_SIGNAL_FALLBACK_MAX_STALE_DAYS"),
            )
        ),
        account_group=account_group,
        service_name=first_non_empty(
            os.getenv("K_SERVICE"),
            runtime_target.service_name,
            group_config.service_name,
        ),
        account_ids=group_config.account_ids,
        runtime_target=runtime_target,
        trusted_runtime_risk_policy=trusted_runtime_risk_policy,
        strategy_metadata=strategy_metadata,
    )
    return settings, group_config, runtime_paths
