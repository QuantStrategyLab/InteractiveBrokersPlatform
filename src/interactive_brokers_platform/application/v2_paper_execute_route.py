"""Isolated ``POST /v2-paper-execute`` route for one V2 paper cycle."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
import logging
import math
import os
import re
from time import perf_counter
from typing import Any

from flask import request
from quant_platform_kit.common.models import ExecutionReport, OrderIntent
from quant_platform_kit.ibkr.connection import connect_ib as _connect_ib
from quant_platform_kit.ibkr.execution import submit_order_intent as _qpk_submit_order_intent

from interactive_brokers_platform.application.v2_paper_route import (
    _intents_preview,
    _json_response,
    _validated_inputs,
)
from interactive_brokers_platform.application.v2_paper_service import (
    V2PaperServiceConfig,
    execute_v2_paper_cycle,
    plan_v2_paper_cycle,
    validate_v2_paper_service_config,
)
from interactive_brokers_platform.application.v2_pre_submit_guard import PaperPositionSnapshot
from interactive_brokers_platform.runtime_config_support import resolve_runtime_target_enabled_env

LOGGER = logging.getLogger(__name__)
SCHEMA = "qsl.ibkr.v2_paper_execute_response.v1"
EXECUTE_FLAG_ENV = "IBKR_V2_PAPER_EXECUTE_ENABLED"
HALT_MARKER_GCS_URI_ENV = "IBKR_V2_PAPER_HALT_MARKER_GCS_URI"
DRY_RUN_ENV = "IBKR_DRY_RUN_ONLY"
CASH_ONLY_ENV = "IBKR_CASH_ONLY_EXECUTION"
FROZEN_NAV_ENV = "IBKR_V2_PAPER_FROZEN_NAV_USD"
RISK_TIER = "BALANCED_COMPOUNDING"
PAPER_PORTS = frozenset({4002, 7497})
DEFAULT_TIF = "DAY"
_BOUND_PAPER_ACCOUNT_RE = re.compile(r"^DU(?:R)?[0-9]+$")
_EXTRA_KEYS = frozenset({"dry_run", "order_type"})
_GCS_PREFIX = "gs:" + "//"
_TERMINAL_ORDER_STATUSES = frozenset({"filled", "cancelled", "apicancelled", "inactive"})


def _refused(reason: str):
    return _json_response({"status": "refused", "reason": reason}, 403)


def _rejected(reason: str, **details: Any):
    return _json_response({"status": "rejected", "reason": reason, **details}, 400)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _strict_true(name: str) -> bool:
    raw = os.environ.get(name)
    return isinstance(raw, str) and raw.lower() == "true"


def _dry_run_flag() -> tuple[bool | None, str | None]:
    raw = os.environ.get(DRY_RUN_ENV)
    if raw is None or raw == "":
        return True, None
    if raw.lower() == "true":
        return True, None
    if raw.lower() == "false":
        return False, None
    return None, "invalid_dry_run_flag"


def _execute_flag_reason() -> str | None:
    raw = os.environ.get(EXECUTE_FLAG_ENV)
    if raw is None or raw.lower() == "false":
        return "v2_paper_execute_disabled"
    if raw.lower() == "true":
        return None
    return "invalid_v2_paper_execute_flag"


def _bound_paper_account(main_mod: Any) -> str | None:
    try:
        values = list(getattr(main_mod, "ACCOUNT_IDS", ()))
    except TypeError:
        return None
    if len(values) != 1 or not isinstance(values[0], str):
        return None
    return values[0] if _BOUND_PAPER_ACCOUNT_RE.fullmatch(values[0]) else None


def _execution_guard(main_mod: Any) -> str | None:
    try:
        raw_runtime_enabled = resolve_runtime_target_enabled_env()
    except (TypeError, ValueError):
        return "runtime_target_must_be_disabled"
    settings = getattr(main_mod, "RUNTIME_SETTINGS", None)
    target = getattr(settings, "runtime_target", None)
    if raw_runtime_enabled or bool(getattr(settings, "runtime_target_enabled", True)):
        return "runtime_target_must_be_disabled"
    if not _strict_true(CASH_ONLY_ENV):
        return "cash_only_execution_required"
    if str(getattr(settings, "ib_gateway_mode", "") or "").lower() != "paper":
        return "paper_gateway_required"
    port = getattr(main_mod, "IB_PORT", None)
    if isinstance(port, bool) or not isinstance(port, int) or port not in PAPER_PORTS:
        return "paper_gateway_port_required"
    if target is None or str(getattr(target, "execution_mode", "") or "").lower() != "paper":
        return "paper_runtime_target_required"
    return None


def _frozen_nav_reason(frozen_paper_nav_usd: float) -> str | None:
    raw = os.environ.get(FROZEN_NAV_ENV)
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or raw != raw.strip():
        return "invalid_frozen_nav_env"
    try:
        env_nav = float(raw)
    except (TypeError, ValueError, OverflowError):
        return "invalid_frozen_nav_env"
    if not math.isfinite(env_nav) or env_nav <= 0.0:
        return "invalid_frozen_nav_env"
    return (
        None
        if math.isclose(frozen_paper_nav_usd, env_nav, rel_tol=0.0, abs_tol=1e-6)
        else "frozen_nav_mismatch"
    )


def _validated_request(body: object, bound_account: str):
    if not isinstance(body, dict):
        return None, "request_body_must_be_a_json_object"
    extras = {key: body[key] for key in _EXTRA_KEYS if key in body}
    dry_run = extras.get("dry_run", False)
    if not isinstance(dry_run, bool):
        return None, "dry_run_must_be_a_boolean"
    order_type = extras.get("order_type", "limit")
    if not isinstance(order_type, str) or order_type not in {"market", "limit"}:
        return None, "order_type_must_be_market_or_limit"
    if not dry_run and "prior_hwm_state" not in body:
        return None, "prior_hwm_state_required"
    base = {key: value for key, value in body.items() if key not in _EXTRA_KEYS}
    base.setdefault("account_id", bound_account)
    inputs, reason = _validated_inputs(base, None)
    if inputs is None:
        return None, reason
    inputs.update(dry_run=dry_run, order_type=order_type)
    return inputs, None


def _build_config(inputs: Mapping[str, Any]) -> V2PaperServiceConfig:
    dry_run = bool(inputs["dry_run"])
    return V2PaperServiceConfig(
        service_name=inputs["service_name"], account_id=inputs["account_id"],
        frozen_paper_nav_usd=inputs["frozen_paper_nav_usd"], execution_mode="paper",
        risk_tier=RISK_TIER, commission_schedule="PRO_TIERED", whole_share_only=True,
        max_half_spread_bps=inputs["max_half_spread_bps"], dry_run_only=dry_run,
        paper_enabled=not dry_run, allow_draft_spec_for_dry_run=False, live_enabled=False,
        pilot_live_enabled=False, kelly_enabled=False, stop_loss_return_enabled=False,
        external_reserve_h_usd=0.0, margin_enabled=False, options_enabled=False,
        futures_enabled=False, required_heartbeat_sources=("ibkr_gateway",),
    )


def _report_payload(report: object) -> dict[str, Any]:
    return {
        "symbol": str(getattr(report, "symbol", "") or ""),
        "side": str(getattr(report, "side", "") or ""),
        "quantity": float(getattr(report, "quantity", 0.0) or 0.0),
        "status": str(getattr(report, "status", "") or ""),
        "broker_order_id": getattr(report, "broker_order_id", None),
    }


def _response_payload(
    plan: Any, *, service_name: str, dry_run: bool,
    submitted: Sequence[object] = (), rejected: Sequence[object] = (),
    blocked: Sequence[object] = (), session_reasons: Sequence[str] = (),
) -> dict[str, Any]:
    orders_placed = len(submitted)
    ok = bool(
        plan.ok and not blocked and not session_reasons and not rejected
        and (dry_run or orders_placed == len(plan.order_intents))
    )
    return {
        "schema": SCHEMA, "status": "ok" if ok else "blocked", "ok": ok,
        "dry_run_only": dry_run, "paper_enabled": not dry_run, "live_enabled": False,
        "service_name": service_name, "risk_tier": plan.risk_tier,
        "spec_version": plan.spec_version, "spec_frozen": bool(plan.spec_frozen),
        "spec_digest": plan.spec_digest, "orders_placed": orders_placed,
        "submitted_reports": [_report_payload(item) for item in submitted],
        "rejected_reports": [_report_payload(item) for item in rejected],
        "blocked_decisions": [item.as_dict() for item in blocked],
        "session_rejected_reasons": list(session_reasons),
        "fail_closed_reasons": list(plan.fail_closed_reasons),
        "target_weights": {k: float(v) for k, v in sorted(plan.effective_target_weights.items())},
        "order_intents_preview": _intents_preview(plan),
    }


def _halt_marker_location(uri: str | None = None) -> tuple[str, str] | None:
    raw = os.environ.get(HALT_MARKER_GCS_URI_ENV) if uri is None else uri
    if not isinstance(raw, str) or not raw.startswith(_GCS_PREFIX):
        return None
    if any(character in raw for character in (" ", "\t", "\n", "\r", "?", "#")):
        return None
    bucket, _, blob = raw[len(_GCS_PREFIX):].partition("/")
    return (bucket, blob) if bucket and blob and not blob.startswith("/") else None


def load_halt_marker(uri: str | None = None) -> object | None:
    """Fetch the central halt marker, returning ``None`` on every uncertainty."""
    location = _halt_marker_location(uri)
    if location is None:
        return None
    try:
        from .v2_pilot_storage import storage_client
        return storage_client().bucket(location[0]).blob(location[1]).download_as_text()
    except Exception as exc:  # noqa: BLE001 - a missing marker fails closed downstream
        LOGGER.warning("v2_paper_halt_marker_unavailable error_type=%s", type(exc).__name__)
        return None


def _probe_heartbeat(ib: Any, connect_elapsed_ms: float, moment: datetime) -> dict[str, Any]:
    status = "ok"
    latency_ms = max(0.0, float(connect_elapsed_ms))
    probe = getattr(ib, "reqCurrentTime", None)
    if callable(probe):
        started = perf_counter()
        try:
            probe()
            latency_ms = max(0.0, (perf_counter() - started) * 1000.0)
        except Exception as exc:  # noqa: BLE001 - failed probe must not report ok
            LOGGER.warning("v2_paper_heartbeat_probe_failed error_type=%s", type(exc).__name__)
            status = "failed"
            latency_ms = max(latency_ms, (perf_counter() - started) * 1000.0)
    return {
        "schema": "qsl.broker_heartbeat.v1", "source": "ibkr_gateway", "status": status,
        "observed_at": moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "latency_ms": float(latency_ms),
    }


def _quantity(value: object) -> float:
    try:
        quantity = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return quantity if math.isfinite(quantity) else 0.0


def _stock_symbol(entity: Any, account_id: str, account: object = None) -> tuple[bool, str]:
    contract = getattr(entity, "contract", None)
    if (getattr(entity, "account", None) if account is None else account) != account_id:
        return False, ""
    if str(getattr(contract, "secType", "") or "").upper() != "STK":
        return False, ""
    return True, str(getattr(contract, "symbol", "") or "").strip().upper()


def _is_working_trade(trade: Any, account_id: str) -> tuple[bool, str, str, float]:
    order = getattr(trade, "order", None)
    is_stock, symbol = _stock_symbol(trade, account_id, getattr(order, "account", None))
    if not is_stock or not symbol:
        return False, "", "", 0.0
    status = str(getattr(getattr(trade, "orderStatus", None), "status", "") or "").strip().lower()
    if status in _TERMINAL_ORDER_STATUSES:
        return False, "", "", 0.0
    qty = _quantity(getattr(getattr(trade, "orderStatus", None), "remaining", 0.0))
    if qty <= 0.0:
        qty = _quantity(getattr(order, "totalQuantity", 0.0))
    action = str(getattr(order, "action", "") or "").upper()
    return qty > 0.0, symbol, action, qty


def inspect_paper_account_state(
    ib: Any, account_id: str, now: Callable[[], datetime]
) -> tuple[PaperPositionSnapshot, bool]:
    positions: dict[str, float] = {}
    for item in ib.positions() or ():
        is_stock, symbol = _stock_symbol(item, account_id)
        quantity = _quantity(getattr(item, "position", 0.0))
        if is_stock and symbol and quantity > 0.0:
            positions[symbol] = positions.get(symbol, 0.0) + quantity
    pending_sells: dict[str, float] = {}
    has_working_orders = False
    for trade in ib.openTrades() or ():
        working, symbol, action, qty = _is_working_trade(trade, account_id)
        if not working:
            continue
        has_working_orders = True
        if action == "SELL":
            pending_sells[symbol] = pending_sells.get(symbol, 0.0) + qty
    snapshot = PaperPositionSnapshot(
        observed_at=now(), positions=positions, pending_sell_quantities=pending_sells
    )
    return snapshot, has_working_orders


class _PaperOrderDelegate:
    """Minimal ExecutionPort calling QPK IBKR submit under V2 pre-submit guards."""

    def __init__(self, ib: Any, account_id: str, wait_seconds: float = 1.0) -> None:
        self._ib = ib
        self._account_id = account_id
        self._wait_seconds = wait_seconds

    def submit_order(self, order: OrderIntent) -> ExecutionReport:
        intent = order if order.time_in_force else replace(order, time_in_force=DEFAULT_TIF)
        from ib_insync import LimitOrder, MarketOrder, Stock

        def _market_order(side: str, qty: float):
            item = MarketOrder(side, qty)
            item.tif = intent.time_in_force or DEFAULT_TIF
            return item

        return _qpk_submit_order_intent(
            self._ib, intent, account_id=self._account_id, wait_seconds=self._wait_seconds,
            stock_factory=lambda symbol, _ex="SMART", _ccy="USD": Stock(symbol, "SMART", "USD"),
            market_order_factory=_market_order, limit_order_factory=LimitOrder,
        )


@contextmanager
def connect_paper_execution_client(
    *, host: str, port: int, client_id: int, timeout: int,
    ib_connector: Callable[..., Any] | None = None,
):
    connector = ib_connector or _connect_ib
    ib = connector(host, port, client_id, timeout=timeout, readonly=False)
    try:
        yield ib
    finally:
        disconnect = getattr(ib, "disconnect", None)
        if callable(disconnect):
            try:
                disconnect()
            except Exception as exc:  # noqa: BLE001 - a failed close must not mask result
                LOGGER.warning("v2_paper_execute_disconnect_failed error_type=%s", type(exc).__name__)


def handle_v2_paper_execute(  # noqa: C901
    main_mod: Any, *, halt_marker_loader: Callable[[], object] | None = None,
    ib_connector: Callable[..., Any] | None = None, now: Callable[[], datetime] | None = None,
    order_wait_seconds: float = 1.0,
):
    flag_reason = _execute_flag_reason()
    if flag_reason is not None:
        return _refused(flag_reason)
    guard_reason = _execution_guard(main_mod)
    if guard_reason is not None:
        return _refused(guard_reason)
    bound_account = _bound_paper_account(main_mod)
    if bound_account is None:
        return _refused("paper_account_binding_required")
    body = request.get_json(silent=True)
    if isinstance(body, dict) and "account_id" in body:
        supplied = body["account_id"]
        if not isinstance(supplied, str) or not supplied:
            return _rejected("account_id_must_be_a_non_empty_string")
        if not _BOUND_PAPER_ACCOUNT_RE.fullmatch(supplied):
            return _refused("paper_account_required")
        if supplied != bound_account:
            return _refused("account_id_mismatch")
    inputs, reason = _validated_request(body, bound_account)
    if inputs is None:
        return _rejected(reason or "invalid_request")
    nav_reason = _frozen_nav_reason(inputs["frozen_paper_nav_usd"])
    if nav_reason is not None:
        return _refused(nav_reason)
    dry_run_env, dry_reason = _dry_run_flag()
    if dry_run_env is None:
        return _refused(dry_reason or "invalid_dry_run_flag")
    dry_run = bool(inputs["dry_run"])
    if dry_run_env and not dry_run:
        return _refused("dry_run_only_enabled")
    try:
        config = _build_config(inputs)
        config_errors = validate_v2_paper_service_config(config)
    except (TypeError, ValueError):
        return _rejected("invalid_v2_paper_service_config")
    if config_errors:
        return _rejected("invalid_v2_paper_service_config", config_errors=list(config_errors))
    common = dict(
        config=config, prior_hwm_state=inputs["prior_hwm_state"], prior_scaling_state=None,
        prior_net_deposits_usd=inputs["prior_net_deposits_usd"], ending_equity_usd=inputs["ending_equity_usd"],
        settled_cash_usd=inputs["settled_cash_usd"], monthly_total_returns=inputs["monthly_total_returns"],
        spy_daily_closes=inputs["spy_daily_closes"], prior_regime_risk_on=inputs["prior_regime_risk_on"],
        prices_usd=inputs["prices_usd"], current_shares=inputs["current_shares"], quotes=inputs["quotes"],
        order_type=inputs["order_type"],
    )
    if dry_run:
        try:
            plan = plan_v2_paper_cycle(**common, owner_confirmed=False)
            payload = _response_payload(plan, service_name=inputs["service_name"], dry_run=True)
            return _json_response(payload, 200 if payload["ok"] else 422)
        except Exception as exc:  # noqa: BLE001 - fail closed without leaking detail
            LOGGER.error("v2_paper_execute_dry_run_failed error_type=%s", type(exc).__name__)
            return _json_response({"status": "error", "reason": "v2_paper_execute_failed"}, 503)
    clock = now or _utc_now
    try:
        started = perf_counter()
        with connect_paper_execution_client(
            host=main_mod.get_ib_host(), port=main_mod.IB_PORT,
            client_id=main_mod.IB_CLIENT_ID, timeout=main_mod.IB_CONNECT_TIMEOUT_SECONDS,
            ib_connector=ib_connector,
        ) as ib:
            observation = _probe_heartbeat(ib, (perf_counter() - started) * 1000.0, clock())
            positions, has_working_orders = inspect_paper_account_state(ib, inputs["account_id"], clock)
            if has_working_orders:
                plan = plan_v2_paper_cycle(**common, owner_confirmed=True, require_frozen_spec=True)
                payload = _response_payload(
                    plan, service_name=inputs["service_name"], dry_run=False,
                    session_reasons=("pending_open_orders_present",),
                )
                return _json_response(payload, 422)
            delegate = _PaperOrderDelegate(ib, inputs["account_id"], wait_seconds=order_wait_seconds)
            result = execute_v2_paper_cycle(
                **common, owner_confirmed=True, delegate=delegate,
                load_halt_marker=halt_marker_loader or load_halt_marker,
                load_heartbeat_observations=lambda: (observation,),
                load_paper_positions=lambda: positions,
                calendar_name="NYSE", timezone_name="America/New_York", now=clock,
            )
        payload = _response_payload(
            result.plan, service_name=inputs["service_name"], dry_run=False,
            submitted=result.submitted_reports, rejected=result.rejected_reports,
            blocked=result.blocked_decisions, session_reasons=result.session_rejected_reasons,
        )
        return _json_response(payload, 200 if result.ok else 422)
    except Exception as exc:  # noqa: BLE001 - sanitize Gateway/runtime failures
        LOGGER.error("v2_paper_execute_failed error_type=%s", type(exc).__name__)
        return _json_response({"status": "error", "reason": "v2_paper_execute_failed"}, 503)
