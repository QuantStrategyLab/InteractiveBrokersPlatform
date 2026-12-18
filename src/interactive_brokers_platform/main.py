"""InteractiveBrokersPlatform HTTP entrypoint.

Thin facade over the platform split modules. Public helpers are
re-exported by explicit name so existing ``import main`` / monkeypatch
call sites keep working. A module facade forwards attribute writes to
the owning implementation module.
"""
from __future__ import annotations

import os
import sys
import types

for _split_module_name in (
    "interactive_brokers_platform.runtime_wiring",
    "interactive_brokers_platform.notifications_runtime",
    "interactive_brokers_platform.strategy_plugins_runtime",
    "interactive_brokers_platform.http_routes",
):
    sys.modules.pop(_split_module_name, None)
del _split_module_name

import interactive_brokers_platform.http_routes as _http_routes
import interactive_brokers_platform.notifications_runtime as _notifications_runtime
import interactive_brokers_platform.runtime_wiring as _runtime_wiring
import interactive_brokers_platform.strategy_plugins_runtime as _strategy_plugins_runtime

from interactive_brokers_platform.runtime_wiring import (
    EXPECTED_EXECUTION_GUARD_REASON_PREFIXES,
    get_project_id,
    get_ib_gateway_ip_mode,
    resolve_gce_instance_ip,
    get_ib_host,
    refresh_ib_host,
    get_ib_gateway_mode,
    get_ib_port,
    get_ib_connect_timeout_seconds,
    get_positive_int_env,
    get_non_negative_float_env,
    _env_flag,
    RUNTIME_SETTINGS,
    IB_HOST,
    IB_PORT,
    IB_CLIENT_ID,
    IB_CONNECT_TIMEOUT_SECONDS,
    IB_CONNECT_ATTEMPTS,
    IB_CONNECT_RETRY_DELAY_SECONDS,
    IB_CLIENT_ID_RETRY_OFFSET,
    IBKR_DRY_RUN_DEADLINE_SECONDS,
    IBKR_DEADLINE_REPORT_GRACE_SECONDS,
    STRATEGY_PROFILE,
    STRATEGY_DISPLAY_NAME,
    _normalize_plugin_mounts_strategy,
    ACCOUNT_GROUP,
    SERVICE_NAME,
    ACCOUNT_IDS,
    PROJECT_ID,
    EXECUTION_BACKEND,
    QUANTCONNECT_PROJECT_ID,
    QUANTCONNECT_NODE_ID,
    MARKET,
    MARKET_CALENDAR,
    MARKET_CURRENCY,
    MARKET_DATA_SYMBOL_SUFFIX,
    MARKET_EXCHANGE,
    MARKET_TIMEZONE,
    STRATEGY_RUNTIME,
    STRATEGY_ENTRYPOINT,
    STRATEGY_SIGNAL_SOURCE,
    STRATEGY_STATUS_ICON,
    SIGNAL_EFFECTIVE_AFTER_TRADING_DAYS,
    FEATURE_RUNTIME_PARAMETERS,
    STRATEGY_RUNTIME_CONFIG,
    SAFE_HAVEN,
    RANKING_POOL,
    CANARY_ASSETS,
    TOP_N,
    SMA_PERIOD,
    CANARY_BAD_THRESHOLD,
    REBALANCE_MONTHS,
    FEATURE_SNAPSHOT_PATH,
    FEATURE_SNAPSHOT_MANIFEST_PATH,
    FEATURE_RUNTIME_CONFIG_PATH,
    FEATURE_RUNTIME_CONFIG_SOURCE,
    RECONCILIATION_OUTPUT_PATH,
    PAPER_LIQUIDATE_ONLY,
    TG_TOKEN,
    TG_CHAT_ID,
    NOTIFY_LANG,
    _NOTIFICATION_CHANNEL,
    _NOTIFICATION_WEBHOOK_URL,
    CASH_RESERVE_RATIO,
    CASH_ONLY_EXECUTION,
    CASH_RESERVE_FLOOR_USD,
    REBALANCE_THRESHOLD_RATIO,
    LIMIT_BUY_PREMIUM,
    DEFAULT_LIMIT_BUY_PREMIUM_BY_SYMBOL,
    SELL_SETTLE_DELAY_SEC,
    HIST_DATA_PACING_SEC,
    SEPARATOR,
    _load_limit_buy_premium_by_symbol,
    LIMIT_BUY_PREMIUM_BY_SYMBOL,
    t,
    strategy_display_name,
    RUNTIME_LOG_CONTEXT,
    resolve_reporting_managed_symbols,
    build_strategy_adapters,
    format_market_data_symbol,
    fetch_market_historical_price_series,
    fetch_market_historical_price_candles,
    fetch_market_fallback_historical_candles,
    fetch_market_quote_snapshots,
    submit_market_order_intent,
    probe_market_order_write_access,
    fetch_market_portfolio_snapshot,
    build_broker_adapters,
    build_composer,
    require_gateway_execution_backend,
    connect_ib,
    resolve_run_as_of_date,
    get_historical_close,
    get_historical_candles,
    _build_cycle_report_summary,
    _build_notification_delivery_log_for_report,
    _build_notification_delivery_summary,
    build_account_notification_lines,
    build_extra_notification_lines,
)

from interactive_brokers_platform.notifications_runtime import (
    _split_env_list,
    send_tg_message,
    _platform_notification_prefix,
    _normalize_account_prefix_label,
    _with_platform_notification_prefix,
    publish_notification,
    _runtime_error_notification_targets,
    _runtime_error_notification_message,
    _notify_runtime_error,
    _notify_runtime_error_legacy,
    _publish_runtime_failure_notification,
    _handle_route_runtime_error,
    _route_with_runtime_error_fallback,
)

from interactive_brokers_platform.strategy_plugins_runtime import (
    load_strategy_plugin_signals,
    attach_strategy_plugin_report,
    build_strategy_plugin_notification_lines,
    build_strategy_plugin_error_notification_lines,
    build_strategy_plugin_alert_messages,
    build_strategy_plugin_alert_state_settings,
    build_strategy_plugin_alert_context_label,
    publish_strategy_plugin_alerts,
)

from interactive_brokers_platform.http_routes import (
    app,
    ensure_event_loop,
    NEW_YORK_TZ,
    STRATEGY_RUN_LOCK,
    _is_execution_failure,
    log_runtime_event,
    build_execution_report,
    persist_execution_report,
    persist_reconciliation_report,
    build_request_log_context,
    _previous_market_session,
    compute_signals,
    _has_signal_snapshot_details,
    _count_orders,
    _account_facts_match_runtime_target,
    get_current_portfolio,
    build_portfolio_snapshot,
    _paper_command_consumer_session_date,
    _paper_command_consumer_runtime_is_isolated,
    run_paper_execution_command_consumer,
    get_market_prices,
    check_order_submitted,
    execute_rebalance,
    _format_liquidation_orders,
    run_paper_liquidation_cycle,
    run_strategy_core,
    attach_signal_data_provenance,
    _handle_request,
    handle_request,
    _handle_dry_run_with_deadline,
    _persist_dry_run_report_with_grace,
    handle_dry_run,
    handle_paper_execution_command_consumer,
    handle_probe,
    _handle_quote_sample,
    handle_quote_sample,
    handle_order_settlement,
    handle_reconciliation,
    handle_live_permission_probe,
    handle_monitor_dispatch,
    health,
)

if os.environ.get("IBKR_V2_PILOT_SERVICE_NAME") or SERVICE_NAME in ("pilot-paper", "pilot-live"):
    # Never expose the general runtime's HTTP handlers on a pilot service.
    from flask import Flask

    app = Flask(__name__, static_folder=None)

if os.environ.get("IBKR_V2_PILOT_SERVICE_NAME"):
    from interactive_brokers_platform.application.v2_pilot_fuse import handle_pilot_fuse
    from interactive_brokers_platform.application.v2_pilot_wiring_config import caller_subjects

    caller_subjects(os.environ)
    app.post("/v2-pilot-fuse")(handle_pilot_fuse)

__all__ = [
    'EXPECTED_EXECUTION_GUARD_REASON_PREFIXES',
    'get_project_id',
    'get_ib_gateway_ip_mode',
    'resolve_gce_instance_ip',
    'get_ib_host',
    'refresh_ib_host',
    'get_ib_gateway_mode',
    'get_ib_port',
    'get_ib_connect_timeout_seconds',
    'get_positive_int_env',
    'get_non_negative_float_env',
    '_env_flag',
    'RUNTIME_SETTINGS',
    'IB_HOST',
    'IB_PORT',
    'IB_CLIENT_ID',
    'IB_CONNECT_TIMEOUT_SECONDS',
    'IB_CONNECT_ATTEMPTS',
    'IB_CONNECT_RETRY_DELAY_SECONDS',
    'IB_CLIENT_ID_RETRY_OFFSET',
    'IBKR_DRY_RUN_DEADLINE_SECONDS',
    'IBKR_DEADLINE_REPORT_GRACE_SECONDS',
    'STRATEGY_PROFILE',
    'STRATEGY_DISPLAY_NAME',
    '_normalize_plugin_mounts_strategy',
    'ACCOUNT_GROUP',
    'SERVICE_NAME',
    'ACCOUNT_IDS',
    'PROJECT_ID',
    'EXECUTION_BACKEND',
    'QUANTCONNECT_PROJECT_ID',
    'QUANTCONNECT_NODE_ID',
    'MARKET',
    'MARKET_CALENDAR',
    'MARKET_CURRENCY',
    'MARKET_DATA_SYMBOL_SUFFIX',
    'MARKET_EXCHANGE',
    'MARKET_TIMEZONE',
    'STRATEGY_RUNTIME',
    'STRATEGY_ENTRYPOINT',
    'STRATEGY_SIGNAL_SOURCE',
    'STRATEGY_STATUS_ICON',
    'SIGNAL_EFFECTIVE_AFTER_TRADING_DAYS',
    'FEATURE_RUNTIME_PARAMETERS',
    'STRATEGY_RUNTIME_CONFIG',
    'SAFE_HAVEN',
    'RANKING_POOL',
    'CANARY_ASSETS',
    'TOP_N',
    'SMA_PERIOD',
    'CANARY_BAD_THRESHOLD',
    'REBALANCE_MONTHS',
    'FEATURE_SNAPSHOT_PATH',
    'FEATURE_SNAPSHOT_MANIFEST_PATH',
    'FEATURE_RUNTIME_CONFIG_PATH',
    'FEATURE_RUNTIME_CONFIG_SOURCE',
    'RECONCILIATION_OUTPUT_PATH',
    'PAPER_LIQUIDATE_ONLY',
    'TG_TOKEN',
    'TG_CHAT_ID',
    'NOTIFY_LANG',
    '_NOTIFICATION_CHANNEL',
    '_NOTIFICATION_WEBHOOK_URL',
    'CASH_RESERVE_RATIO',
    'CASH_ONLY_EXECUTION',
    'CASH_RESERVE_FLOOR_USD',
    'REBALANCE_THRESHOLD_RATIO',
    'LIMIT_BUY_PREMIUM',
    'DEFAULT_LIMIT_BUY_PREMIUM_BY_SYMBOL',
    'SELL_SETTLE_DELAY_SEC',
    'HIST_DATA_PACING_SEC',
    'SEPARATOR',
    '_load_limit_buy_premium_by_symbol',
    'LIMIT_BUY_PREMIUM_BY_SYMBOL',
    't',
    'strategy_display_name',
    'RUNTIME_LOG_CONTEXT',
    'resolve_reporting_managed_symbols',
    'build_strategy_adapters',
    'format_market_data_symbol',
    'fetch_market_historical_price_series',
    'fetch_market_historical_price_candles',
    'fetch_market_fallback_historical_candles',
    'fetch_market_quote_snapshots',
    'submit_market_order_intent',
    'probe_market_order_write_access',
    'fetch_market_portfolio_snapshot',
    'build_broker_adapters',
    'build_composer',
    'require_gateway_execution_backend',
    'connect_ib',
    'resolve_run_as_of_date',
    'get_historical_close',
    'get_historical_candles',
    '_build_cycle_report_summary',
    '_build_notification_delivery_log_for_report',
    '_build_notification_delivery_summary',
    'build_account_notification_lines',
    'build_extra_notification_lines',
    '_split_env_list',
    'send_tg_message',
    '_platform_notification_prefix',
    '_normalize_account_prefix_label',
    '_with_platform_notification_prefix',
    'publish_notification',
    '_runtime_error_notification_targets',
    '_runtime_error_notification_message',
    '_notify_runtime_error',
    '_notify_runtime_error_legacy',
    '_publish_runtime_failure_notification',
    '_handle_route_runtime_error',
    '_route_with_runtime_error_fallback',
    'load_strategy_plugin_signals',
    'attach_strategy_plugin_report',
    'build_strategy_plugin_notification_lines',
    'build_strategy_plugin_error_notification_lines',
    'build_strategy_plugin_alert_messages',
    'build_strategy_plugin_alert_state_settings',
    'build_strategy_plugin_alert_context_label',
    'publish_strategy_plugin_alerts',
    'app',
    'ensure_event_loop',
    'NEW_YORK_TZ',
    'STRATEGY_RUN_LOCK',
    '_is_execution_failure',
    'log_runtime_event',
    'build_execution_report',
    'persist_execution_report',
    'persist_reconciliation_report',
    'build_request_log_context',
    '_previous_market_session',
    'compute_signals',
    '_has_signal_snapshot_details',
    '_count_orders',
    '_account_facts_match_runtime_target',
    'get_current_portfolio',
    'build_portfolio_snapshot',
    '_paper_command_consumer_session_date',
    '_paper_command_consumer_runtime_is_isolated',
    'run_paper_execution_command_consumer',
    'get_market_prices',
    'check_order_submitted',
    'execute_rebalance',
    '_format_liquidation_orders',
    'run_paper_liquidation_cycle',
    'run_strategy_core',
    'attach_signal_data_provenance',
    '_handle_request',
    'handle_request',
    '_handle_dry_run_with_deadline',
    '_persist_dry_run_report_with_grace',
    'handle_dry_run',
    'handle_paper_execution_command_consumer',
    'handle_probe',
    '_handle_quote_sample',
    'handle_quote_sample',
    'handle_order_settlement',
    'handle_reconciliation',
    'handle_live_permission_probe',
    'handle_monitor_dispatch',
    'health',
]

_IMPL_MODULES = (
    _runtime_wiring,
    _notifications_runtime,
    _strategy_plugins_runtime,
    _http_routes,
)

class _InteractiveBrokersMainFacade(types.ModuleType):
    """Forward attribute writes to the owning implementation module."""

    def __getattr__(self, name: str):
        for module in _IMPL_MODULES:
            if name in module.__dict__:
                return module.__dict__[name]
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    def __setattr__(self, name: str, value):
        super().__setattr__(name, value)
        for module in _IMPL_MODULES:
            if name in module.__dict__:
                setattr(module, name, value)

sys.modules[__name__].__class__ = _InteractiveBrokersMainFacade

if os.environ.get("IBKR_V2_PILOT_OBSERVE_ENABLED") == "true":
    from interactive_brokers_platform.entrypoints.v2_pilot_observe_route import register_observe_route

    register_observe_route(sys.modules[__name__])

if os.environ.get("IBKR_V2_PILOT_SERVICE_NAME"):
    from interactive_brokers_platform.entrypoints.v2_pilot_execute_route import register_execute_route
    from interactive_brokers_platform.entrypoints.v2_pilot_reauthorize_route import register_reauthorize_route
    from interactive_brokers_platform.entrypoints.v2_pilot_register_route import register_registration_route
    from interactive_brokers_platform.entrypoints.v2_pilot_status_route import register_status_route

    register_execute_route(sys.modules[__name__])
    register_reauthorize_route(sys.modules[__name__])
    register_registration_route(sys.modules[__name__])
    register_status_route(sys.modules[__name__])

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
