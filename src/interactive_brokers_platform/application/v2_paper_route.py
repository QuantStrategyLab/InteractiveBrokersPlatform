"""Isolated, strictly read-only HTTP route for the frozen V2 paper planner.

The route exposes ``plan_v2_paper_cycle`` only. It never builds an execution
port, never calls ``execute_v2_paper_cycle`` and never opens a Gateway session,
so ``orders_placed`` is always ``0`` and the standing safety locks stay off.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
from collections.abc import Mapping
from typing import Any

from flask import request

from interactive_brokers_platform.application.http_routes import _resolve_quote_sample_guard
from interactive_brokers_platform.application.v2_paper_service import (
    V2PaperServiceConfig, V2QuoteSnapshot, plan_v2_paper_cycle, validate_v2_paper_service_config,
)
from interactive_brokers_platform.runtime_config_support import resolve_runtime_target_enabled_env
from quant_platform_kit.risk import FlowAdjustedHwmState

LOGGER = logging.getLogger(__name__)
SCHEMA = "qsl.ibkr.v2_paper_dry_run_response.v1"
ROUTE_FLAG_ENV = "IBKR_V2_PAPER_ROUTE_ENABLED"
DEFAULT_SERVICE_NAME = "ibkr-v2-paper-balanced"
DEFAULT_MAX_HALF_SPREAD_BPS = 25.0
MAX_ALLOWED_HALF_SPREAD_BPS = 500.0
RISK_TIER = "BALANCED_COMPOUNDING"
_QUOTE_KEYS = frozenset({"bid", "ask"})

_PAPER_ACCOUNT_RE = re.compile(r"^DU(?:R)?[0-9]+$")
_TWR_FIELDS = ("twr_index", "twr_peak_index", "bankroll_twr_index", "bankroll_twr_peak_index")
_HWM_FIELDS = frozenset(
    {"equity_usd", "governed_hwm_usd", "external_reserve_h_usd", "underwater_sessions", *_TWR_FIELDS}
)
_ALLOWED_KEYS = frozenset(
    "service_name account_id frozen_paper_nav_usd prior_net_deposits_usd "
    "ending_equity_usd settled_cash_usd monthly_total_returns spy_daily_closes "
    "prior_regime_risk_on prices_usd current_shares quotes prior_hwm_state "
    "max_half_spread_bps".split()
)

def _json_response(payload: Mapping[str, Any], status_code: int):
    return (
        json.dumps(
            dict(payload), ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), allow_nan=False,
        ),
        status_code,
        {"Content-Type": "application/json"},
    )

def _refused(reason: str):
    return _json_response({"status": "refused", "reason": reason}, 403)

def _rejected(reason: str, **details: Any):
    return _json_response({"status": "rejected", "reason": reason, **details}, 400)

def _is_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False

def _is_positive(value: object) -> bool:
    return _is_number(value) and float(value) > 0.0

def _is_non_negative_int(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= 0

def _is_symbol(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()

def _route_flag() -> tuple[bool, str | None]:
    raw = os.environ.get(ROUTE_FLAG_ENV)
    if raw is None:
        return False, "v2_paper_route_disabled"
    normalized = raw.lower()
    if normalized == "true":
        return True, None
    if normalized == "false":
        return False, "v2_paper_route_disabled"
    return False, "invalid_v2_paper_route_flag"

def _resolve_guard(main_mod: Any):
    try:
        raw_enabled = resolve_runtime_target_enabled_env()
    except (TypeError, ValueError):
        return _refused("invalid_runtime_target_flag")
    settings = getattr(main_mod, "RUNTIME_SETTINGS", None)
    target = getattr(settings, "runtime_target", None)
    refusal = _resolve_quote_sample_guard(
        os.environ,
        runtime_target_enabled=bool(getattr(settings, "runtime_target_enabled", True)),
        raw_runtime_target_enabled=raw_enabled,
        ib_gateway_mode=getattr(settings, "ib_gateway_mode", None),
        ib_gateway_port=getattr(main_mod, "IB_PORT", None),
        runtime_target_present=target is not None,
        runtime_target_execution_mode=getattr(target, "execution_mode", None),
    )
    if refusal is not None:
        # Keep the shared refusal contract but make every boundary guard 403.
        return _refused(refusal[1])
    return None

def _default_account_id(main_mod: Any) -> str | None:
    try:
        values = list(getattr(main_mod, "ACCOUNT_IDS", ()))
    except TypeError:
        return None
    if len(values) != 1 or not isinstance(values[0], str):
        return None
    return values[0] if _PAPER_ACCOUNT_RE.fullmatch(values[0]) else None

def _parse_returns(value: object) -> dict[str, list[float]] | str:
    if not isinstance(value, dict) or not value:
        return "monthly_total_returns_must_be_a_non_empty_object"
    parsed: dict[str, list[float]] = {}
    for symbol, series in value.items():
        if not _is_symbol(symbol):
            return "monthly_total_returns_symbol_invalid"
        if not isinstance(series, list) or not series:
            return "monthly_total_returns_values_must_be_non_empty_lists"
        if not all(_is_number(item) for item in series):
            return "monthly_total_returns_must_contain_finite_numbers"
        parsed[symbol] = [float(item) for item in series]
    return parsed

def _parse_closes(value: object) -> list[float] | str:
    if not isinstance(value, list) or not value:
        return "spy_daily_closes_must_be_a_non_empty_list"
    if not all(_is_positive(item) for item in value):
        return "spy_daily_closes_must_be_positive_finite_numbers"
    return [float(item) for item in value]

def _parse_prices(value: object) -> dict[str, float] | str:
    if not isinstance(value, dict) or not value:
        return "prices_usd_must_be_a_non_empty_object"
    if not all(_is_symbol(symbol) and _is_positive(price) for symbol, price in value.items()):
        return "prices_usd_must_be_positive_finite_numbers"
    return {symbol: float(price) for symbol, price in value.items()}

def _parse_shares(value: object) -> dict[str, int] | str:
    if not isinstance(value, dict):
        return "current_shares_must_be_an_object"
    if not all(_is_symbol(symbol) and _is_non_negative_int(qty) for symbol, qty in value.items()):
        return "current_shares_must_be_non_negative_integers"
    return {symbol: int(qty) for symbol, qty in value.items()}

def _parse_quotes(value: object) -> dict[str, V2QuoteSnapshot] | str:
    if not isinstance(value, dict) or not value:
        return "quotes_must_be_a_non_empty_object"
    parsed: dict[str, V2QuoteSnapshot] = {}
    for symbol, quote in value.items():
        if not _is_symbol(symbol) or not isinstance(quote, dict):
            return "quotes_must_map_symbols_to_bid_ask_objects"
        if set(quote) - _QUOTE_KEYS:
            return "quotes_unknown_keys"
        bid, ask = quote.get("bid"), quote.get("ask")
        if not _is_positive(bid) or not _is_positive(ask):
            return "quotes_must_contain_positive_finite_bid_and_ask"
        if float(bid) > float(ask):
            return "quotes_bid_cannot_exceed_ask"
        parsed[symbol] = V2QuoteSnapshot(symbol=symbol, bid_usd=float(bid), ask_usd=float(ask))
    return parsed

def _parse_hwm(value: object, *, ending_equity: float, frozen_nav: float):
    if value is None:
        return FlowAdjustedHwmState(
            equity_usd=ending_equity,
            governed_hwm_usd=max(ending_equity, frozen_nav),
        )
    if not isinstance(value, dict):
        return "prior_hwm_state_must_be_an_object"
    if set(value) - _HWM_FIELDS:
        return "prior_hwm_state_unknown_keys"
    equity, governed = value.get("equity_usd"), value.get("governed_hwm_usd")
    if not _is_positive(equity) or not _is_positive(governed):
        return "prior_hwm_state_requires_positive_equity_and_governed_hwm"
    reserve = value.get("external_reserve_h_usd", 0.0)
    if not _is_number(reserve) or float(reserve) != 0.0:
        return "external_reserve_h_must_be_zero"
    twr = {key: value.get(key, 1.0) for key in _TWR_FIELDS}
    if not all(_is_positive(item) for item in twr.values()):
        return "prior_hwm_state_twr_values_must_be_positive"
    underwater = value.get("underwater_sessions", 0)
    if not _is_non_negative_int(underwater):
        return "prior_hwm_state_underwater_sessions_must_be_non_negative"
    return FlowAdjustedHwmState(
        equity_usd=float(equity),
        governed_hwm_usd=float(governed),
        external_reserve_h_usd=0.0,
        underwater_sessions=int(underwater),
        **{key: float(item) for key, item in twr.items()},
    )

def _required_amounts(body: Mapping[str, Any]) -> dict[str, float] | str:
    amounts: dict[str, float] = {}
    for key in ("frozen_paper_nav_usd", "prior_net_deposits_usd", "ending_equity_usd"):
        if key not in body:
            return f"{key}_required"
        if not _is_positive(body[key]):
            return f"{key}_must_be_a_positive_number"
        amounts[key] = float(body[key])
    if "settled_cash_usd" not in body:
        return "settled_cash_usd_required"
    if not _is_number(body["settled_cash_usd"]) or float(body["settled_cash_usd"]) < 0.0:
        return "settled_cash_usd_must_be_a_non_negative_number"
    amounts["settled_cash_usd"] = float(body["settled_cash_usd"])
    return amounts

def _validated_inputs(body: object, main_mod: Any):
    if not isinstance(body, dict):
        return None, "request_body_must_be_a_json_object"
    if set(body) - _ALLOWED_KEYS:
        return None, "unknown_request_keys"

    service_name = body.get(
        "service_name", os.environ.get("IBKR_V2_PAPER_SERVICE_NAME", DEFAULT_SERVICE_NAME)
    )
    if not isinstance(service_name, str) or not service_name:
        return None, "service_name_must_be_a_non_empty_string"
    if "account_id" in body:
        account_id = body["account_id"]
        if not isinstance(account_id, str) or not account_id:
            return None, "account_id_must_be_a_non_empty_string"
    else:
        account_id = _default_account_id(main_mod)
        if not isinstance(account_id, str) or not account_id:
            return None, "account_id_required"

    amounts = _required_amounts(body)
    if isinstance(amounts, str):
        return None, amounts
    if not isinstance(body.get("prior_regime_risk_on"), bool):
        return None, "prior_regime_risk_on_must_be_a_boolean"
    max_bps = body.get("max_half_spread_bps", DEFAULT_MAX_HALF_SPREAD_BPS)
    if not _is_positive(max_bps) or float(max_bps) > MAX_ALLOWED_HALF_SPREAD_BPS:
        return None, "max_half_spread_bps_must_be_within_bounds"

    parsers = {
        "monthly_total_returns": _parse_returns(body.get("monthly_total_returns")),
        "spy_daily_closes": _parse_closes(body.get("spy_daily_closes")),
        "prices_usd": _parse_prices(body.get("prices_usd")),
        "current_shares": _parse_shares(body.get("current_shares", {})),
        "quotes": _parse_quotes(body.get("quotes")),
    }
    for value in parsers.values():
        if isinstance(value, str):
            return None, value
    if "prior_hwm_state" in body:
        raw_hwm = body["prior_hwm_state"]
        if not isinstance(raw_hwm, dict):
            return None, "prior_hwm_state_must_be_an_object"
    else:
        raw_hwm = None
    hwm = _parse_hwm(
        raw_hwm,
        ending_equity=amounts["ending_equity_usd"],
        frozen_nav=amounts["frozen_paper_nav_usd"],
    )
    if isinstance(hwm, str):
        return None, hwm
    return (
        {
            "service_name": service_name,
            "account_id": account_id,
            "prior_net_deposits_usd": amounts["prior_net_deposits_usd"],
            "ending_equity_usd": amounts["ending_equity_usd"],
            "settled_cash_usd": amounts["settled_cash_usd"],
            "frozen_paper_nav_usd": amounts["frozen_paper_nav_usd"],
            "prior_regime_risk_on": body["prior_regime_risk_on"],
            "max_half_spread_bps": float(max_bps),
            "prior_hwm_state": hwm,
            **parsers,
        },
        None,
    )

def _build_config(inputs: Mapping[str, Any]) -> V2PaperServiceConfig:
    return V2PaperServiceConfig(
        service_name=inputs["service_name"],
        account_id=inputs["account_id"],
        frozen_paper_nav_usd=inputs["frozen_paper_nav_usd"],
        execution_mode="paper",
        risk_tier=RISK_TIER,
        commission_schedule="PRO_TIERED",
        whole_share_only=True,
        max_half_spread_bps=inputs["max_half_spread_bps"],
        dry_run_only=True,
        paper_enabled=False,
        allow_draft_spec_for_dry_run=False,
        live_enabled=False,
        pilot_live_enabled=False,
        kelly_enabled=False,
        stop_loss_return_enabled=False,
        external_reserve_h_usd=0.0,
        margin_enabled=False,
        options_enabled=False,
        futures_enabled=False,
    )

def _intents_preview(plan: Any) -> list[dict[str, Any]]:
    preview: list[dict[str, Any]] = []
    for intent in plan.order_intents:
        proposal = plan.proposals.get(intent.symbol)
        preview.append(
            {
                "symbol": intent.symbol,
                "side": intent.side,
                "quantity": float(intent.quantity),
                "order_type": intent.order_type,
                "limit_price": None if intent.limit_price is None else float(intent.limit_price),
                "time_in_force": intent.time_in_force,
                "estimated_notional_usd": (
                    None if proposal is None else float(proposal.estimated_notional_usd)
                ),
                "estimated_commission_usd": (
                    None if proposal is None else float(proposal.estimated_commission_usd)
                ),
            }
        )
    return preview

def _plan_response(plan: Any, *, service_name: str, max_half_spread_bps: float):
    scaling = plan.scaling_decision
    payload = {
        "schema": SCHEMA,
        "status": "ok" if plan.ok else "blocked",
        "ok": bool(plan.ok),
        "dry_run_only": True,
        "paper_enabled": False,
        "live_enabled": False,
        "orders_placed": 0,
        "service_name": service_name,
        "max_half_spread_bps": float(max_half_spread_bps),
        "risk_tier": plan.risk_tier,
        "spec_version": plan.spec_version,
        "spec_status": plan.spec_status,
        "spec_frozen": bool(plan.spec_frozen),
        "spec_digest": plan.spec_digest,
        "lambda_eff": plan.lambda_eff,
        "dd_eff": None if scaling is None else scaling.dd_eff_current,
        "dd_act": None if scaling is None else scaling.state.dd_act,
        "risk_action": None if scaling is None else scaling.action.value,
        "target_weights": {
            symbol: float(weight)
            for symbol, weight in sorted(plan.effective_target_weights.items())
        },
        "whole_share_deviation_pp": float(plan.effective_deviation_pp),
        "simplified_fallback_used": bool(plan.used_simplified_fallback),
        "v7_spread_tripped": bool(plan.v7_spread_collar_tripped),
        "v7_spread_reasons": list(plan.v7_spread_reasons),
        "order_intents_preview": _intents_preview(plan),
        "fail_closed_reasons": list(plan.fail_closed_reasons),
    }
    return _json_response(payload, 200 if plan.ok else 422)

def handle_v2_paper_dry_run(main_mod: Any):
    """Plan one frozen V2 paper cycle without dispatching any order."""

    enabled, flag_reason = _route_flag()
    if not enabled:
        return _refused(flag_reason or "v2_paper_route_disabled")

    guard_response = _resolve_guard(main_mod)
    if guard_response is not None:
        return guard_response

    inputs, reason = _validated_inputs(request.get_json(silent=True), main_mod)
    if inputs is None:
        return _rejected(reason or "invalid_request")

    try:
        config = _build_config(inputs)
        config_errors = validate_v2_paper_service_config(config)
    except (TypeError, ValueError):
        return _rejected("invalid_v2_paper_service_config")
    if config_errors:
        return _rejected("invalid_v2_paper_service_config", config_errors=list(config_errors))

    try:
        plan = plan_v2_paper_cycle(
            config=config,
            prior_hwm_state=inputs["prior_hwm_state"],
            prior_scaling_state=None,
            prior_net_deposits_usd=inputs["prior_net_deposits_usd"],
            ending_equity_usd=inputs["ending_equity_usd"],
            settled_cash_usd=inputs["settled_cash_usd"],
            monthly_total_returns=inputs["monthly_total_returns"],
            spy_daily_closes=inputs["spy_daily_closes"],
            prior_regime_risk_on=inputs["prior_regime_risk_on"],
            prices_usd=inputs["prices_usd"],
            current_shares=inputs["current_shares"],
            quotes=inputs["quotes"],
            spec=None,
            spec_path=None,
            rebalance=True,
            owner_confirmed=False,
        )
        return _plan_response(
            plan,
            service_name=inputs["service_name"],
            max_half_spread_bps=inputs["max_half_spread_bps"],
        )
    except Exception as exc:  # noqa: BLE001 - fail closed without leaking detail
        LOGGER.exception("v2_paper_dry_run_failed error_type=%s", type(exc).__name__)
        return _json_response({"status": "error", "reason": "v2_paper_dry_run_failed"}, 503)
