"""Pure parsing, signal, snapshot and runtime-config helpers for strategy_runtime."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import timedelta
from typing import Any

import pandas as pd
import pandas_market_calendars as market_calendars

from quant_platform_kit.common.strategy_contracts import build_execution_timing_metadata
from quant_platform_kit.common.strategy_plugins import attach_strategy_plugin_metadata
from quant_platform_kit.risk.contracts import SmallAccountRiskHoldPolicy

from interactive_brokers_platform.runtime_config_support import (
    PlatformRuntimeSettings,
    load_russell_regime_configuration,
)

DEFAULT_CASH_RESERVE_RATIO = 0.0
DEFAULT_REBALANCE_THRESHOLD_RATIO = 0.02
_FEATURE_SNAPSHOT_INPUT = "feature_snapshot"
DCA_PROFILES = frozenset({"nasdaq_sp500_smart_dca", "ibit_smart_dca"})
IBIT_ZSCORE_EXIT_PROFILE = "ibit_smart_dca"
_MARKET_HISTORY_INPUT = "market_history"
_MARKET_DATA_INPUT = "market_data"
_BENCHMARK_HISTORY_INPUT = "benchmark_history"
_DERIVED_INDICATORS_INPUT = "derived_indicators"
_PORTFOLIO_SNAPSHOT_INPUT = "portfolio_snapshot"
_SOXL_PROFILE = "soxl_soxx_trend_income"

_OPTION_CHAIN_FETCH_RULES = {
    "tqqq_leaps_growth_v1": {
        "underlier": "TQQQ",
        "rights": ("C",),
        "min_dte": 540,
        "max_dte": 930,
        "target_dte": 730,
        "strike_range_pct": (0.45, 1.30),
        "max_expirations": 3,
        "max_contracts": 72,
    },
    "qqq_leaps_growth_v1": {
        "underlier": "QQQ",
        "rights": ("C",),
        "min_dte": 540,
        "max_dte": 930,
        "target_dte": 730,
        "strike_range_pct": (0.45, 1.30),
        "max_expirations": 3,
        "max_contracts": 72,
    },
    "soxx_put_credit_spread_income_v1": {
        "underlier": "SOXX",
        "rights": ("P",),
        "min_dte": 25,
        "max_dte": 65,
        "target_dte": 45,
        "strike_range_pct": (0.65, 1.02),
        "max_expirations": 3,
        "max_contracts": 72,
    },
}


def _snapshot_signal_runtime_config(
    profile: str,
    runtime_config: Mapping[str, Any],
    *,
    manifest_default_config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Strip platform cash_reserve_ratio from snapshot signal kwargs unless declared in manifest.

    Platform-level `reserved_cash_ratio` is applied at the execution layer via
    `LoadedStrategyRuntime.cash_reserve_ratio` (`max(execution_cash_reserve_ratio, reserved_cash_ratio)`).
    Snapshot strategies that do not declare `cash_reserve_ratio` in `manifest.default_config`
    (such as `global_etf_rotation` and `russell_top50_leader_rotation`) must not receive that
    execution-only key in `build_target_weights` kwargs. When manifest defaults are unavailable
    or not a mapping, fail closed by stripping `cash_reserve_ratio`.
    """
    del profile
    signal_config = dict(runtime_config)
    if not isinstance(manifest_default_config, Mapping) or "cash_reserve_ratio" not in manifest_default_config:
        signal_config.pop("cash_reserve_ratio", None)
    return signal_config


def _tqqq_execution_timing_metadata(signal_date: pd.Timestamp, market_calendar: str) -> dict[str, Any]:
    sessions = market_calendars.get_calendar(market_calendar).valid_days(
        start_date=pd.Timestamp(signal_date).date() + timedelta(days=1),
        end_date=pd.Timestamp(signal_date).date() + timedelta(days=14),
    )
    if len(sessions) == 0:
        raise ValueError("IBKR TQQQ next market session is unavailable")
    metadata = build_execution_timing_metadata(
        signal_date=signal_date,
        signal_effective_after_trading_days=1,
    )
    metadata["effective_date"] = pd.Timestamp(sessions[0]).date().isoformat()
    metadata["execution_calendar_source"] = market_calendar
    return metadata


def _parse_small_account_hold_policy(raw: Any) -> SmallAccountRiskHoldPolicy | None:
    """Parse optional deployment hold policy; invalid shapes return None."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        return None
    try:
        return SmallAccountRiskHoldPolicy(
            enabled=raw["enabled"],
            hold_below_nav=raw["hold_below_nav"],
            require_cash_only=raw.get("require_cash_only", True),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _verified_nav_from_capabilities(capabilities: Mapping[str, Any]) -> float | None:
    capital_base = capabilities.get("capital_base")
    if capital_base is None:
        return None
    try:
        nav = float(capital_base.target_equity)
    except (TypeError, ValueError, AttributeError):
        return None
    if nav <= 0.0:
        return None
    return nav


def _portfolio_weight_map_from_snapshot(
    portfolio_snapshot: Any,
    *,
    verified_nav: float | None,
) -> dict[str, float] | None:
    if portfolio_snapshot is None or verified_nav is None or verified_nav <= 0.0:
        return None
    positions = getattr(portfolio_snapshot, "positions", None)
    if positions is None:
        return None
    weights: dict[str, float] = {}
    try:
        for position in positions:
            symbol = str(getattr(position, "symbol", "") or "").strip().upper()
            try:
                market_value = float(position.market_value)
            except (TypeError, ValueError, AttributeError):
                continue
            if not symbol or market_value <= 0.0:
                continue
            weights[symbol] = weights.get(symbol, 0.0) + market_value / verified_nav
    except TypeError:
        return None
    return weights or None


def _get_direct_market_history_profiles() -> frozenset[str]:
    try:
        from hk_equity_strategies import get_direct_market_history_profiles
    except (ImportError, AttributeError):  # pragma: no cover - compatibility fallback
        return frozenset()
    return frozenset(
        str(profile).strip().lower()
        for profile in get_direct_market_history_profiles()
    )


def _requires_materialized_market_history(strategy_profile: str) -> bool:
    return str(strategy_profile or "").strip().lower() in _get_direct_market_history_profiles()


def _loaded_history_to_rows(history):
    if (
        hasattr(history, "items")
        and not hasattr(history, "columns")
        and not isinstance(history, Mapping)
    ):
        return [
            {"date": date_value, "close": close_value}
            for date_value, close_value in history.items()
        ]
    return history


def required_trend_ma_window(config: Mapping[str, Any]) -> int:
    """Return the manifest/merged ``trend_ma_window``; never guess a default.

    The merged runtime config starts from ``manifest.default_config``, so the key
    is always present for semiconductor-rotation profiles. A missing or invalid
    value now fails closed instead of silently using 150 (RS-08 fix 2).
    """
    raw = config.get("trend_ma_window") if isinstance(config, Mapping) else None
    if raw is None or isinstance(raw, bool) or str(raw).strip() == "":
        raise ValueError("trend_ma_window missing from merged strategy config (manifest default_config)")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"trend_ma_window must be an integer, got {raw!r}") from exc
    if value <= 0 or value != float(raw):
        raise ValueError(f"trend_ma_window must be a positive integer, got {raw!r}")
    return value


def _normalize_symbols(symbols) -> tuple[str, ...]:
    normalized = []
    for symbol in symbols or ():
        text = str(symbol or "").strip().upper()
        if text:
            normalized.append(text)
    return tuple(dict.fromkeys(normalized))


def _extract_latest_positive_close(price_history) -> float | None:
    if price_history is None:
        return None
    if isinstance(price_history, pd.DataFrame):
        if price_history.empty:
            return None
        if "close" in price_history.columns:
            series = price_history["close"]
        else:
            series = price_history.iloc[:, 0]
        values = pd.to_numeric(series, errors="coerce").dropna()
        values = values[values > 0]
        if values.empty:
            return None
        return float(values.iloc[-1])
    if isinstance(price_history, pd.Series):
        values = pd.to_numeric(price_history, errors="coerce").dropna()
        values = values[values > 0]
        if values.empty:
            return None
        return float(values.iloc[-1])
    values = []
    try:
        iterator = iter(price_history)
    except TypeError:
        iterator = iter((price_history,))
    for item in iterator:
        if isinstance(item, Mapping):
            candidate = item.get("close")
        else:
            candidate = getattr(item, "close", item)
        try:
            numeric = float(candidate)
        except (TypeError, ValueError):
            continue
        if numeric > 0.0:
            values.append(numeric)
    return float(values[-1]) if values else None


def _as_bool(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "y", "on"}:
            return True
        if normalized in {"0", "false", "no", "n", "off"}:
            return False
    return bool(value)


def _option_overlay_recipe_live_allowed(recipe: str) -> bool:
    try:
        from us_equity_strategies.option_overlay import OPTION_OVERLAY_RESEARCH_CANDIDATES
    except Exception:
        return False
    candidate = OPTION_OVERLAY_RESEARCH_CANDIDATES.get(str(recipe or "").strip())
    if not isinstance(candidate, Mapping):
        return False
    return (
        str(candidate.get("status") or "").strip().lower() == "live"
        and candidate.get("promotion_evidence") is True
    )


def _attach_strategy_plugin_metadata(
    portfolio_snapshot: Any | None,
    strategy_plugin_signals,
) -> Any | None:
    if portfolio_snapshot is None or not strategy_plugin_signals:
        return portfolio_snapshot
    return attach_strategy_plugin_metadata(portfolio_snapshot, tuple(strategy_plugin_signals or ()))


def _market_history_symbols(
    merged_runtime_config: Mapping[str, Any],
    manifest_default_config: Mapping[str, Any] | None,
) -> tuple[str, ...]:
    raw_symbols = (
        merged_runtime_config.get("universe_symbols")
        or dict(manifest_default_config or {}).get("universe_symbols")
        or merged_runtime_config.get("managed_symbols")
        or ()
    )
    if isinstance(raw_symbols, str):
        raw_symbols = raw_symbols.replace(";", ",").split(",")
    return tuple(
        dict.fromkeys(
            str(symbol).strip()
            for symbol in raw_symbols
            if str(symbol).strip()
        )
    )


def _configured_strategy_symbols(
    merged_runtime_config: Mapping[str, Any],
    *,
    include_ranking_pool: bool = False,
) -> tuple[str, ...]:
    candidates: list[str] = []
    raw_managed = merged_runtime_config.get("managed_symbols", ())
    if isinstance(raw_managed, str):
        raw_managed = raw_managed.replace(";", ",").split(",")
    candidates.extend(str(symbol) for symbol in raw_managed or ())
    if include_ranking_pool:
        raw_pool = merged_runtime_config.get("ranking_pool", ())
        if isinstance(raw_pool, str):
            raw_pool = raw_pool.replace(";", ",").split(",")
        candidates.extend(str(symbol) for symbol in raw_pool or ())
    safe_haven_symbol = str(merged_runtime_config.get("safe_haven") or "").strip()
    if safe_haven_symbol and candidates:
        candidates.append(safe_haven_symbol)
    return tuple(
        dict.fromkeys(
            symbol.strip().upper()
            for symbol in candidates
            if symbol.strip()
        )
    )


def _project_portfolio_snapshot(
    portfolio_snapshot: Any | None,
    strategy_symbols,
    *,
    cash_only_execution: bool,
) -> Any | None:
    if portfolio_snapshot is None or not strategy_symbols:
        return portfolio_snapshot
    if not hasattr(portfolio_snapshot, "positions"):
        return portfolio_snapshot
    from us_equity_strategies.cash_only_equity import (
        normalize_account_state_from_snapshot,
    )
    from quant_platform_kit.common.runtime_inputs import (
        build_account_state_from_portfolio_snapshot,
        build_portfolio_snapshot_from_account_state,
    )

    account_state = build_account_state_from_portfolio_snapshot(
        portfolio_snapshot,
        strategy_symbols=strategy_symbols,
    )
    account_state = normalize_account_state_from_snapshot(
        account_state,
        portfolio_snapshot,
        cash_only_execution=cash_only_execution,
    )
    return build_portfolio_snapshot_from_account_state(
        account_state,
        strategy_symbols=strategy_symbols,
        as_of=getattr(portfolio_snapshot, "as_of", None),
        metadata=getattr(portfolio_snapshot, "metadata", {}) or {},
    )


def _enrich_portfolio_metadata(
    metadata: dict[str, Any],
    portfolio_snapshot: Any | None,
    *,
    cash_only_execution: bool,
) -> dict[str, Any]:
    if portfolio_snapshot is None:
        return metadata
    from us_equity_strategies.cash_only_equity import resolve_raw_cash_from_snapshot

    enriched = dict(metadata)
    enriched["cash_only_execution"] = bool(cash_only_execution)
    enriched["portfolio_total_equity"] = float(getattr(portfolio_snapshot, "total_equity", 0.0) or 0.0)
    enriched["liquid_cash"] = resolve_raw_cash_from_snapshot(portfolio_snapshot)
    enriched["market_values"] = {
        str(getattr(position, "symbol", "") or "").strip().upper(): float(
            getattr(position, "market_value", 0.0) or 0.0
        )
        for position in getattr(portfolio_snapshot, "positions", ()) or ()
        if str(getattr(position, "symbol", "") or "").strip()
    }
    from interactive_brokers_platform.application.portfolio_risk_diagnostics import extract_portfolio_risk_diagnostics

    enriched.update(extract_portfolio_risk_diagnostics(portfolio_snapshot))
    return enriched


def _build_direct_market_data_inputs(
    *,
    profile: str,
    merged_runtime_config: Mapping[str, Any],
    ib,
    historical_close_loader: Callable[..., Any],
) -> Mapping[str, Any]:
    if profile != "us_equity_combo_leveraged":
        raise ValueError(f"Unsupported market_data strategy profile {profile!r}")

    trend_symbol = str(merged_runtime_config.get("market_data_trend_symbol") or "SPY").strip().upper()
    raw_regime_symbols = merged_runtime_config.get("market_data_regime_symbols") or ("SPY", "QQQ", "SOXX")
    if isinstance(raw_regime_symbols, str):
        regime_symbols = tuple(
            symbol.strip().upper()
            for symbol in raw_regime_symbols.split(",")
            if symbol.strip()
        )
    else:
        regime_symbols = tuple(
            str(symbol).strip().upper()
            for symbol in raw_regime_symbols
            if str(symbol).strip()
        )
    regime_symbols = tuple(dict.fromkeys((trend_symbol, *regime_symbols)))
    ma_window = int(
        merged_runtime_config.get(
            "market_data_ma_window",
            merged_runtime_config.get("sma_period", 200),
        )
    )
    slope_window = int(merged_runtime_config.get("market_data_slope_window") or 20)
    if ma_window <= 0:
        raise ValueError("market_data_ma_window must be positive")
    if slope_window <= 1:
        raise ValueError("market_data_slope_window must be greater than 1")

    def load_close_series(symbol: str) -> pd.Series:
        history = historical_close_loader(
            ib,
            symbol,
            duration=str(merged_runtime_config.get("market_data_history_duration") or "2 Y"),
            bar_size=str(merged_runtime_config.get("market_data_history_bar_size") or "1 day"),
        )
        if isinstance(history, pd.DataFrame):
            if "close" in history.columns:
                close_values = history["close"]
            else:
                close_values = history.iloc[:, 0]
        elif isinstance(history, pd.Series):
            close_values = history
        else:
            close_values = [
                item.get("close") if isinstance(item, Mapping) else getattr(item, "close", item)
                for item in (history or ())
            ]
        close_series = pd.to_numeric(pd.Series(close_values), errors="coerce").dropna()
        close_series = close_series[close_series > 0]
        if len(close_series) < ma_window:
            raise ValueError(
                f"{profile} requires at least {ma_window} positive {symbol} closes, "
                f"got {len(close_series)}"
            )
        return close_series

    market_data: dict[str, Any] = {
        "trend_symbol": trend_symbol,
        "trend_symbols": regime_symbols,
        "trend_ma_window": ma_window,
        "trend_slope_window": slope_window,
        "regime_indicators": {},
    }
    for symbol in regime_symbols:
        close_series = load_close_series(symbol)
        price = float(close_series.iloc[-1])
        ma_value = float(close_series.tail(ma_window).mean())
        rolling_ma = close_series.rolling(slope_window).mean()
        slope_positive = bool(len(rolling_ma.dropna()) >= 2 and rolling_ma.iloc[-1] > rolling_ma.iloc[-2])
        key = symbol.lower()
        market_data[f"{key}_above_ma200"] = price > ma_value
        market_data[f"{key}_price"] = price
        market_data[f"{key}_ma200"] = ma_value
        market_data[f"{key}_ma20_slope_positive"] = slope_positive
        market_data["regime_indicators"][key] = {
            "price": price,
            "ma200": ma_value,
            "above_ma200": price > ma_value,
            "ma20_slope_positive": slope_positive,
            "history_observation_count": int(len(close_series)),
        }
        if symbol == trend_symbol:
            market_data.update(
                {
                    "trend_price": price,
                    "trend_ma": ma_value,
                    "history_observation_count": int(len(close_series)),
                }
            )
    return {
        _MARKET_DATA_INPUT: market_data,
    }


def _build_snapshot_close_map(
    feature_snapshot,
    *,
    managed_symbols: tuple[str, ...],
) -> dict[str, float]:
    if not managed_symbols:
        return {}
    try:
        frame = pd.DataFrame(feature_snapshot)
    except Exception:
        return {}
    if frame.empty or "symbol" not in frame.columns or "close" not in frame.columns:
        return {}
    frame = frame.copy()
    frame["symbol"] = frame["symbol"].astype(str).str.strip().str.upper()
    frame = frame[frame["symbol"].isin({str(symbol).strip().upper() for symbol in managed_symbols})]
    if frame.empty:
        return {}
    close_series = pd.to_numeric(frame["close"], errors="coerce")
    frame = frame.assign(close_numeric=close_series)
    frame = frame[frame["close_numeric"].notna() & frame["close_numeric"].gt(0)]
    if frame.empty:
        return {}
    deduped = frame.drop_duplicates(subset=["symbol"], keep="last")
    return {
        str(row["symbol"]): float(row["close_numeric"])
        for _, row in deduped.iterrows()
    }


def _build_runtime_overrides(runtime_settings: PlatformRuntimeSettings) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    if runtime_settings.strategy_profile == "russell_top50_leader_rotation":
        evidence = load_russell_regime_configuration(runtime_settings.strategy_config_path)
        if "market_regime_control_expected" in evidence:
            overrides["market_regime_control_expected"] = evidence["market_regime_control_expected"]
    reserved_cash_floor_usd = getattr(runtime_settings, "reserved_cash_floor_usd", 0.0)
    reserved_cash_ratio = getattr(runtime_settings, "reserved_cash_ratio", None)
    if float(reserved_cash_floor_usd or 0.0) > 0.0:
        overrides["reserved_cash_floor_usd"] = float(reserved_cash_floor_usd)
    if reserved_cash_ratio is not None and float(reserved_cash_ratio or 0.0) > 0.0:
        overrides["reserved_cash_ratio"] = float(reserved_cash_ratio)
        overrides["cash_reserve_ratio"] = float(reserved_cash_ratio)
    if (
        str(getattr(runtime_settings, "strategy_profile", "") or "").strip() == _SOXL_PROFILE
        and bool(getattr(runtime_settings, "cash_only_execution", True))
    ):
        overrides["option_overlay_enabled"] = False
        overrides["option_growth_overlay_enabled"] = False
        overrides["option_income_overlay_enabled"] = False
    income_layer_enabled = getattr(runtime_settings, "income_layer_enabled", None)
    income_layer_start_usd = getattr(runtime_settings, "income_layer_start_usd", None)
    income_layer_max_ratio = getattr(runtime_settings, "income_layer_max_ratio", None)
    if income_layer_enabled is not None:
        overrides["income_layer_enabled"] = income_layer_enabled
    if income_layer_start_usd is not None:
        overrides["income_layer_start_usd"] = income_layer_start_usd
    if income_layer_max_ratio is not None:
        overrides["income_layer_max_ratio"] = income_layer_max_ratio
    _apply_dca_runtime_overrides(runtime_settings, overrides)
    _apply_ibit_zscore_exit_runtime_overrides(runtime_settings, overrides)
    return overrides


def _apply_dca_runtime_overrides(
    runtime_settings: PlatformRuntimeSettings,
    overrides: dict[str, Any],
) -> None:
    if runtime_settings.strategy_profile not in DCA_PROFILES:
        return
    dca_mode = getattr(runtime_settings, "dca_mode", None)
    dca_base_investment_usd = getattr(runtime_settings, "dca_base_investment_usd", None)
    if dca_mode is not None:
        overrides["investment_amount_mode"] = "fixed"
        overrides["smart_multiplier_enabled"] = dca_mode == "smart"
    if dca_base_investment_usd is not None:
        overrides["base_investment_usd"] = dca_base_investment_usd


def _apply_ibit_zscore_exit_runtime_overrides(
    runtime_settings: PlatformRuntimeSettings,
    overrides: dict[str, Any],
) -> None:
    if runtime_settings.strategy_profile != IBIT_ZSCORE_EXIT_PROFILE:
        return
    for setting_name, override_name in (
        ("ibit_zscore_exit_enabled", "ibit_zscore_exit_enabled"),
        ("ibit_zscore_exit_mode", "ibit_zscore_exit_mode"),
        ("ibit_zscore_exit_parking_symbol", "ibit_zscore_exit_parking_symbol"),
        ("ibit_zscore_exit_risk_reduced_exposure", "ibit_zscore_exit_risk_reduced_exposure"),
        ("ibit_zscore_exit_risk_off_exposure", "ibit_zscore_exit_risk_off_exposure"),
        (
            "ibit_zscore_exit_allow_outside_execution_window",
            "ibit_zscore_exit_allow_outside_execution_window",
        ),
    ):
        value = getattr(runtime_settings, setting_name, None)
        if value is not None:
            overrides[override_name] = value
