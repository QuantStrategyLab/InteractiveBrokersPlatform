from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Callable

from quant_platform_kit.cloud import get_secret_store
from quant_platform_kit.common.runtime_config import (
    first_non_empty,
    resolve_bool_value,
    resolve_cash_only_execution_env,
    resolve_dry_run_env,
    resolve_float_env,
    resolve_optional_bool_env,
    resolve_optional_dca_mode_env,
    resolve_optional_ibit_zscore_exit_mode_env,
    resolve_optional_positive_float_env,
    resolve_optional_symbol_env,
    resolve_split_env_list,
    resolve_strategy_runtime_path_settings,
)
from quant_platform_kit.common.runtime_target import (
    RuntimeTarget,
    resolve_runtime_target_from_env,
)
from quant_platform_kit.common.live_continuity import runtime_target_permits_standard_execution
from quant_platform_kit.common.broker_costs import (
    BrokerCostProfile,
    minimum_economic_order_notional_usd,
)
from interactive_brokers_platform.strategy_registry import (
    IBKR_PLATFORM,
    STRATEGY_CATALOG,
    resolve_strategy_definition,
    resolve_strategy_metadata,
)

from .v2_pilot_profiles import load_russell_regime_configuration
from .v2_pilot_settings import (
    DEFAULT_IBKR_MIN_ORDER_NOTIONAL_USD,
    DEFAULT_RESERVED_CASH_FLOOR_USD,
    DEFAULT_SAFE_HAVEN_CASH_SUBSTITUTE_THRESHOLD_USD,
    EXECUTION_BACKEND_GATEWAY,
    load_startup_settings,
    AccountGroupConfig,
    EXECUTION_BACKEND_QUANTCONNECT,
    SUPPORTED_EXECUTION_BACKENDS,
    DEFAULT_IBKR_MIN_ORDER_FEE_USD,
    DEFAULT_IBKR_MAX_FIXED_FEE_BPS,
    _load_trusted_runtime_risk_policy,
    resolve_non_negative_float_env,
    resolve_optional_non_negative_float_env,
    resolve_optional_bool_env_value,
    resolve_optional_ratio_env,
    resolve_runtime_target_enabled_env,
    resolve_account_group,
    load_account_group_config,
    parse_account_group_configs,
    load_secret_payload,
    parse_account_ids,
    parse_optional_int,
    normalize_optional_string,
    require_group_string,
    require_group_int,
    resolve_execution_backend,
    resolve_ib_gateway_mode,
    resolve_ib_gateway_port,
    resolve_ib_gateway_ip_mode,
)

DEFAULT_ACCOUNT_GROUP = "default"
DEFAULT_MARKET = "US"
DEFAULT_MARKET_CALENDAR = "NYSE"
DEFAULT_MARKET_CURRENCY = "USD"
DEFAULT_MARKET_DATA_SYMBOL_SUFFIX = ""
DEFAULT_MARKET_EXCHANGE = "SMART"
DEFAULT_MARKET_TIMEZONE = "America/New_York"
HK_MARKET = "HK"
HK_MARKET_CALENDAR = "XHKG"
HK_MARKET_CURRENCY = "HKD"
HK_MARKET_DATA_SYMBOL_SUFFIX = ".HK"
HK_MARKET_EXCHANGE = "SEHK"
HK_MARKET_TIMEZONE = "Asia/Hong_Kong"


def resolve_market(raw_value: str | None, *, account_group: str) -> str:
    for candidate in (raw_value, account_group):
        value = str(candidate or "").strip().upper()
        if not value:
            continue
        normalized = value.replace("-", "_")
        parts = {part for part in normalized.split("_") if part}
        if value in {HK_MARKET, "HONG_KONG", "HONGKONG"} or HK_MARKET in parts:
            return HK_MARKET
        if value in {DEFAULT_MARKET, "USA", "NYSE", "NASDAQ"} or DEFAULT_MARKET in parts:
            return DEFAULT_MARKET
    return DEFAULT_MARKET


def market_default_settings(market: str) -> dict[str, str]:
    if market == HK_MARKET:
        return {
            "market_calendar": HK_MARKET_CALENDAR,
            "market_currency": HK_MARKET_CURRENCY,
            "market_data_symbol_suffix": HK_MARKET_DATA_SYMBOL_SUFFIX,
            "market_exchange": HK_MARKET_EXCHANGE,
            "market_timezone": HK_MARKET_TIMEZONE,
        }
    return {
        "market_calendar": DEFAULT_MARKET_CALENDAR,
        "market_currency": DEFAULT_MARKET_CURRENCY,
        "market_data_symbol_suffix": DEFAULT_MARKET_DATA_SYMBOL_SUFFIX,
        "market_exchange": DEFAULT_MARKET_EXCHANGE,
        "market_timezone": DEFAULT_MARKET_TIMEZONE,
    }


def normalize_market_data_symbol_suffix(raw_value: str | None) -> str:
    value = str(raw_value or "").strip().upper()
    if not value:
        return ""
    return value if value.startswith(".") else f".{value}"


@dataclass(frozen=True)
class PlatformRuntimeSettings:
    project_id: str | None
    ib_gateway_instance_name: str
    ib_gateway_zone: str
    ib_gateway_mode: str
    ib_gateway_port: int
    ib_gateway_ip_mode: str
    ib_client_id: int
    strategy_profile: str
    strategy_display_name: str
    strategy_domain: str
    strategy_target_mode: str | None
    strategy_artifact_root: str | None
    strategy_artifact_dir: str | None
    feature_snapshot_path: str | None
    feature_snapshot_manifest_path: str | None
    strategy_config_path: str | None
    strategy_config_source: str | None
    reconciliation_output_path: str | None
    dry_run_only: bool
    ib_gateway_project_id: str | None = None
    feature_snapshot_fallback_mode: str | None = None
    feature_snapshot_fallback_cache_dir: str | None = None
    feature_snapshot_fallback_max_stale_days: int | None = None
    runtime_target_enabled: bool = False
    market: str = DEFAULT_MARKET
    market_calendar: str = DEFAULT_MARKET_CALENDAR
    market_currency: str = DEFAULT_MARKET_CURRENCY
    market_data_symbol_suffix: str = DEFAULT_MARKET_DATA_SYMBOL_SUFFIX
    market_exchange: str = DEFAULT_MARKET_EXCHANGE
    market_timezone: str = DEFAULT_MARKET_TIMEZONE
    quantity_step: float = 1.0
    min_order_notional: float = DEFAULT_IBKR_MIN_ORDER_NOTIONAL_USD
    reserved_cash_floor_usd: float = DEFAULT_RESERVED_CASH_FLOOR_USD
    reserved_cash_ratio: float | None = None
    safe_haven_cash_substitute_threshold_usd: float = DEFAULT_SAFE_HAVEN_CASH_SUBSTITUTE_THRESHOLD_USD
    cash_only_execution: bool = True
    income_layer_enabled: bool | None = None
    income_layer_start_usd: float | None = None
    income_layer_max_ratio: float | None = None
    dca_mode: str | None = None
    dca_base_investment_usd: float | None = None
    ibit_zscore_exit_enabled: bool | None = None
    ibit_zscore_exit_mode: str | None = None
    ibit_zscore_exit_parking_symbol: str | None = None
    ibit_zscore_exit_risk_reduced_exposure: float | None = None
    ibit_zscore_exit_risk_off_exposure: float | None = None
    ibit_zscore_exit_allow_outside_execution_window: bool | None = None
    market_signal_handoff_index_uri: str | None = None
    market_signal_handoff_manifest_uri: str | None = None
    market_signal_consumption_audit_uri: str | None = None
    market_signal_cache_dir: str | None = None
    market_signal_required: bool = False
    market_signal_fallback_mode: str | None = None
    market_signal_max_stale_days: int | None = None
    account_group: str = DEFAULT_ACCOUNT_GROUP
    service_name: str | None = None
    account_ids: tuple[str, ...] = ()
    tg_token: str | None = None
    tg_chat_id: str | None = None
    notify_lang: str = "en"
    strategy_plugin_mounts_json: str | None = None
    quantconnect_project_id: int | None = None
    quantconnect_node_id: str | None = None
    quantconnect_compile_id: str | None = None
    quantconnect_version_id: str | None = None
    quantconnect_credentials_secret_name: str | None = None
    quantconnect_brokerage_secret_name: str | None = None
    strategy_plugin_alert_channels: tuple[str, ...] = ()
    strategy_plugin_alert_email_recipients: tuple[str, ...] = ()
    strategy_plugin_alert_email_sender_email: str | None = None
    strategy_plugin_alert_email_sender_password: str | None = None
    strategy_plugin_alert_email_smtp_host: str | None = None
    strategy_plugin_alert_email_smtp_port: str | None = None
    strategy_plugin_alert_email_smtp_security: str | None = None
    strategy_plugin_alert_sms_recipients: tuple[str, ...] = ()
    strategy_plugin_alert_sms_provider: str | None = None
    strategy_plugin_alert_sms_account_id: str | None = None
    strategy_plugin_alert_sms_auth_token: str | None = None
    strategy_plugin_alert_sms_sender: str | None = None
    strategy_plugin_alert_sms_messaging_service_id: str | None = None
    strategy_plugin_alert_sms_api_base_url: str | None = None
    strategy_plugin_alert_sms_body_max_chars: str | None = None
    strategy_plugin_alert_push_recipients: tuple[str, ...] = ()
    strategy_plugin_alert_push_provider: str | None = None
    strategy_plugin_alert_push_app_token: str | None = None
    strategy_plugin_alert_push_access_token: str | None = None
    strategy_plugin_alert_push_api_base_url: str | None = None
    strategy_plugin_alert_push_device: str | None = None
    strategy_plugin_alert_push_priority: str | None = None
    strategy_plugin_alert_push_tags: str | None = None
    strategy_plugin_alert_push_body_max_chars: str | None = None
    strategy_plugin_alert_telegram_chat_ids: tuple[str, ...] = ()
    strategy_plugin_alert_telegram_bot_token: str | None = None
    strategy_plugin_alert_telegram_api_base_url: str | None = None
    strategy_plugin_alert_telegram_parse_mode: str | None = None
    strategy_plugin_alert_telegram_disable_web_page_preview: str | None = None
    strategy_plugin_alert_telegram_body_max_chars: str | None = None
    notification_channel: str = "telegram"
    wecom_webhook_url: str | None = None
    dingtalk_webhook_url: str | None = None
    feishu_webhook_url: str | None = None
    serverchan_webhook_url: str | None = None
    trusted_runtime_risk_policy: Mapping[str, Any] | None = None
    runtime_target: RuntimeTarget | None = None
    strategy_metadata: Any = None
    execution_backend: str = EXECUTION_BACKEND_GATEWAY


def _runtime_target_market_value(runtime_target: RuntimeTarget, field: str) -> str | None:
    value = getattr(runtime_target, field, None)
    if value is not None and str(value).strip():
        return str(value).strip()
    raw = os.getenv("QSL_RUNTIME_TARGET_JSON") or os.getenv("RUNTIME_TARGET_JSON")
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    value = payload.get(field) if isinstance(payload, dict) else None
    return str(value).strip() if value is not None and str(value).strip() else None


def _market_settings(runtime_target: RuntimeTarget, account_group: str) -> dict[str, Any]:
    market = resolve_market(
        first_non_empty(
            os.getenv("IBKR_MARKET"),
            _runtime_target_market_value(runtime_target, "market"),
        ),
        account_group=account_group,
    )
    market_defaults = market_default_settings(market)
    return dict(
        market=market,
        market_calendar=first_non_empty(
            os.getenv("IBKR_MARKET_CALENDAR"),
            _runtime_target_market_value(runtime_target, "market_calendar"),
            market_defaults["market_calendar"],
        ),
        market_currency=first_non_empty(
            os.getenv("IBKR_MARKET_CURRENCY"),
            market_defaults["market_currency"],
        ).upper(),
        market_data_symbol_suffix=normalize_market_data_symbol_suffix(
            first_non_empty(
                os.getenv("IBKR_MARKET_DATA_SYMBOL_SUFFIX"),
                market_defaults["market_data_symbol_suffix"],
            )
        ),
        market_exchange=first_non_empty(
            os.getenv("IBKR_MARKET_EXCHANGE"),
            market_defaults["market_exchange"],
        ).upper(),
        market_timezone=first_non_empty(
            os.getenv("IBKR_MARKET_TIMEZONE"),
            _runtime_target_market_value(runtime_target, "market_timezone"),
            market_defaults["market_timezone"],
        ),
        quantity_step=1.0,
        market_signal_handoff_index_uri=first_non_empty(
            os.getenv("IBKR_MARKET_SIGNAL_HANDOFF_INDEX_URI"),
            os.getenv("MARKET_SIGNAL_HANDOFF_INDEX_URI"),
        ),
        market_signal_handoff_manifest_uri=first_non_empty(
            os.getenv("IBKR_MARKET_SIGNAL_HANDOFF_MANIFEST_URI"),
            os.getenv("MARKET_SIGNAL_HANDOFF_MANIFEST_URI"),
        ),
        market_signal_consumption_audit_uri=first_non_empty(
            os.getenv("IBKR_MARKET_SIGNAL_CONSUMPTION_AUDIT_URI"),
            os.getenv("MARKET_SIGNAL_CONSUMPTION_AUDIT_URI"),
        ),
        market_signal_cache_dir=first_non_empty(
            os.getenv("IBKR_MARKET_SIGNAL_CACHE_DIR"),
            os.getenv("MARKET_SIGNAL_CACHE_DIR"),
        ),
        market_signal_required=resolve_bool_value(
            first_non_empty(
                os.getenv("IBKR_MARKET_SIGNAL_REQUIRED"),
                os.getenv("MARKET_SIGNAL_REQUIRED"),
                "false",
            )
        ),
        market_signal_fallback_mode=first_non_empty(
            os.getenv("IBKR_MARKET_SIGNAL_FALLBACK_MODE"),
            os.getenv("MARKET_SIGNAL_FALLBACK_MODE"),
        ),
    )


def _alert_settings() -> dict[str, Any]:
    return dict(
        strategy_plugin_alert_channels=resolve_split_env_list("STRATEGY_PLUGIN_ALERT_CHANNELS"),
        strategy_plugin_alert_email_recipients=resolve_split_env_list(
            "STRATEGY_PLUGIN_ALERT_EMAIL_RECIPIENTS"
        ),
        strategy_plugin_alert_email_sender_email=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_EMAIL_SENDER_EMAIL")
        ),
        strategy_plugin_alert_email_sender_password=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_EMAIL_SENDER_PASSWORD")
        ),
        strategy_plugin_alert_email_smtp_host=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_EMAIL_SMTP_HOST")
        ),
        strategy_plugin_alert_email_smtp_port=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_EMAIL_SMTP_PORT")
        ),
        strategy_plugin_alert_email_smtp_security=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_EMAIL_SMTP_SECURITY")
        ),
        strategy_plugin_alert_sms_recipients=resolve_split_env_list(
            "STRATEGY_PLUGIN_ALERT_SMS_RECIPIENTS"
        ),
        strategy_plugin_alert_sms_provider=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_SMS_PROVIDER")
        ),
        strategy_plugin_alert_sms_account_id=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_SMS_ACCOUNT_ID")
        ),
        strategy_plugin_alert_sms_auth_token=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_SMS_AUTH_TOKEN")
        ),
        strategy_plugin_alert_sms_sender=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_SMS_SENDER")
        ),
        strategy_plugin_alert_sms_messaging_service_id=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_SMS_MESSAGING_SERVICE_ID")
        ),
        strategy_plugin_alert_sms_api_base_url=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_SMS_API_BASE_URL")
        ),
        strategy_plugin_alert_sms_body_max_chars=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_SMS_BODY_MAX_CHARS")
        ),
    )


def _push_and_telegram_settings() -> dict[str, Any]:
    return dict(
        strategy_plugin_alert_push_recipients=resolve_split_env_list(
            "STRATEGY_PLUGIN_ALERT_PUSH_RECIPIENTS"
        ),
        strategy_plugin_alert_push_provider=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_PUSH_PROVIDER")
        ),
        strategy_plugin_alert_push_app_token=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_PUSH_APP_TOKEN")
        ),
        strategy_plugin_alert_push_access_token=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_PUSH_ACCESS_TOKEN")
        ),
        strategy_plugin_alert_push_api_base_url=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_PUSH_API_BASE_URL")
        ),
        strategy_plugin_alert_push_device=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_PUSH_DEVICE")
        ),
        strategy_plugin_alert_push_priority=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_PUSH_PRIORITY")
        ),
        strategy_plugin_alert_push_tags=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_PUSH_TAGS")
        ),
        strategy_plugin_alert_push_body_max_chars=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_PUSH_BODY_MAX_CHARS")
        ),
        strategy_plugin_alert_telegram_chat_ids=resolve_split_env_list(
            "STRATEGY_PLUGIN_ALERT_TELEGRAM_CHAT_IDS"
        ),
        strategy_plugin_alert_telegram_bot_token=first_non_empty(
            os.getenv("QSL_STRATEGY_PLUGIN_ALERT_TELEGRAM_BOT_TOKEN")
            or os.getenv("STRATEGY_PLUGIN_ALERT_TELEGRAM_BOT_TOKEN")
        ),
        strategy_plugin_alert_telegram_api_base_url=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_TELEGRAM_API_BASE_URL")
        ),
        strategy_plugin_alert_telegram_parse_mode=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_TELEGRAM_PARSE_MODE")
        ),
        strategy_plugin_alert_telegram_disable_web_page_preview=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_TELEGRAM_DISABLE_WEB_PAGE_PREVIEW")
        ),
        strategy_plugin_alert_telegram_body_max_chars=first_non_empty(
            os.getenv("STRATEGY_PLUGIN_ALERT_TELEGRAM_BODY_MAX_CHARS")
        ),
    )


def load_platform_runtime_settings(
    *,
    project_id_resolver: Callable[[], str | None],
    logger: Callable[[str], None] = print,
    secret_client_factory: Callable[[], Any] | None = None,
) -> PlatformRuntimeSettings:
    settings, group_config, runtime_paths = load_startup_settings(
        project_id_resolver=project_id_resolver, logger=logger, secret_client_factory=secret_client_factory,
    )
    return PlatformRuntimeSettings(
        **settings,
        strategy_display_name=runtime_paths.strategy_display_name,
        strategy_domain=runtime_paths.strategy_domain,
        strategy_target_mode=runtime_paths.strategy_target_mode,
        strategy_artifact_root=runtime_paths.strategy_artifact_root,
        strategy_artifact_dir=runtime_paths.strategy_artifact_dir,
        feature_snapshot_path=runtime_paths.feature_snapshot_path,
        feature_snapshot_manifest_path=runtime_paths.feature_snapshot_manifest_path,
        strategy_config_source=runtime_paths.strategy_config_source,
        reconciliation_output_path=runtime_paths.reconciliation_output_path,
        feature_snapshot_fallback_mode=first_non_empty(
            os.getenv("IBKR_FEATURE_SNAPSHOT_FALLBACK_MODE"),
            os.getenv("FEATURE_SNAPSHOT_FALLBACK_MODE"),
        ),
        feature_snapshot_fallback_cache_dir=first_non_empty(
            os.getenv("IBKR_FEATURE_SNAPSHOT_FALLBACK_CACHE_DIR"),
            os.getenv("FEATURE_SNAPSHOT_FALLBACK_CACHE_DIR"),
        ),
        **_market_settings(settings["runtime_target"], settings["account_group"]),
        tg_token=os.getenv("TELEGRAM_TOKEN"),
        tg_chat_id=os.getenv("QSL_GLOBAL_TELEGRAM_CHAT_ID") or os.getenv("GLOBAL_TELEGRAM_CHAT_ID"),
        notify_lang=os.getenv("QSL_NOTIFY_LANG") or os.getenv("NOTIFY_LANG", "en"),
        strategy_plugin_mounts_json=(
            os.getenv("IBKR_STRATEGY_PLUGIN_MOUNTS_JSON")
            or os.getenv("QSL_STRATEGY_PLUGIN_MOUNTS_JSON")
            or os.getenv("STRATEGY_PLUGIN_MOUNTS_JSON")
        ),
        quantconnect_project_id=group_config.quantconnect_project_id,
        quantconnect_node_id=group_config.quantconnect_node_id,
        quantconnect_compile_id=group_config.quantconnect_compile_id,
        quantconnect_version_id=group_config.quantconnect_version_id,
        quantconnect_credentials_secret_name=group_config.quantconnect_credentials_secret_name,
        quantconnect_brokerage_secret_name=group_config.quantconnect_brokerage_secret_name,
        **_alert_settings(),
        **_push_and_telegram_settings(),
        notification_channel=os.getenv("NOTIFICATION_CHANNEL", "telegram"),
        wecom_webhook_url=os.getenv("NOTIFICATION_WECOM_WEBHOOK_URL"),
        dingtalk_webhook_url=os.getenv("NOTIFICATION_DINGTALK_WEBHOOK_URL"),
        feishu_webhook_url=os.getenv("NOTIFICATION_FEISHU_WEBHOOK_URL"),
        serverchan_webhook_url=os.getenv("NOTIFICATION_SERVERCHAN_WEBHOOK_URL"),
    )


def resolve_strategy_profile(raw_value: str | None) -> str:
    return resolve_strategy_definition(
        raw_value,
        platform_id=IBKR_PLATFORM,
    ).profile
