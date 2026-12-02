"""IBKR order submission adapters for platform-specific broker quirks."""

from __future__ import annotations

import os
from dataclasses import replace
from typing import Any, Callable

from interactive_brokers_platform.application.account_new_risk_gate_support import (
    evaluate_cycle_new_risk_admission,
    get_cycle_snapshot,
    is_effective_new_risk_gate_enabled,
    new_risk_buy_prohibited,
)
from interactive_brokers_platform.runtime_config_support import (
    DEFAULT_MARKET_CALENDAR,
    DEFAULT_MARKET_TIMEZONE,
)
from quant_platform_kit.common.models import ExecutionReport, OrderIntent
from quant_platform_kit.execution import SessionGuardedExecutionPort
from quant_platform_kit.ibkr.execution import submit_order_intent as _submit_order_intent

DEFAULT_TIME_IN_FORCE = "DAY"


def _stock_factory_for_market(
    stock_factory: Callable[..., Any] | None,
    *,
    exchange: str,
    currency: str,
) -> Callable[..., Any]:
    def factory(symbol: str, _exchange: str = "SMART", _currency: str = "USD") -> Any:
        factory_impl = stock_factory
        if factory_impl is None:
            from ib_insync import Stock

            factory_impl = Stock
        return factory_impl(symbol, exchange, currency)

    return factory


def _intent_with_default_time_in_force(order_intent: OrderIntent) -> OrderIntent:
    if order_intent.time_in_force:
        return order_intent
    return replace(order_intent, time_in_force=DEFAULT_TIME_IN_FORCE)


def _market_order_factory_with_time_in_force(
    market_order_factory: Callable[..., Any] | None,
    *,
    time_in_force: str,
) -> Callable[..., Any]:
    def factory(side: str, quantity: float) -> Any:
        factory_impl = market_order_factory
        if factory_impl is None:
            from ib_insync import MarketOrder

            factory_impl = MarketOrder
        order = factory_impl(side, quantity)
        order.tif = time_in_force
        return order

    return factory


def probe_order_write_access(
    ib: Any,
    *,
    symbol: str,
    account_id: str,
    stock_factory: Callable[..., Any] | None = None,
    market_order_factory: Callable[..., Any] | None = None,
    stock_exchange: str = "SMART",
    stock_currency: str = "USD",
) -> Any:
    """Verify order-write access with an IBKR what-if order that cannot execute."""

    what_if_order = getattr(ib, "whatIfOrder", None)
    if not callable(what_if_order):
        raise RuntimeError("IBKR connection does not support what-if orders")

    normalized_symbol = str(symbol or "").strip().upper()
    normalized_account_id = str(account_id or "").strip()
    if not normalized_symbol or not normalized_account_id:
        raise ValueError("IBKR what-if probe requires a symbol and account_id")

    contract = _stock_factory_for_market(
        stock_factory,
        exchange=str(stock_exchange or "SMART").upper(),
        currency=str(stock_currency or "USD").upper(),
    )(normalized_symbol)
    order = _market_order_factory_with_time_in_force(
        market_order_factory,
        time_in_force=DEFAULT_TIME_IN_FORCE,
    )("BUY", 1)
    order.account = normalized_account_id
    order.whatIf = True
    order.transmit = True
    return what_if_order(contract, order)


class _SubmitOrderAdapter:
    """Minimal ExecutionPort adapter around one bound IBKR submit call."""

    def __init__(self, submit: Callable[[OrderIntent], ExecutionReport]) -> None:
        self._submit = submit

    def submit_order(self, order: OrderIntent) -> ExecutionReport:
        return self._submit(order)


def submit_order_intent(
    ib: Any,
    order_intent: OrderIntent,
    *,
    account_id: str | None = None,
    wait_seconds: float = 1.0,
    stock_factory: Callable[..., Any] | None = None,
    option_factory: Callable[..., Any] | None = None,
    combo_contract_factory: Callable[..., Any] | None = None,
    combo_leg_factory: Callable[..., Any] | None = None,
    market_order_factory: Callable[..., Any] | None = None,
    limit_order_factory: Callable[..., Any] | None = None,
    stock_exchange: str = "SMART",
    stock_currency: str = "USD",
    market_calendar: str | None = None,
    market_timezone: str | None = None,
    reduction_position: float | None = None,
    reduction_pending_quantity: float | None = None,
) -> ExecutionReport:
    """Submit an IBKR order with explicit TIF to avoid account-preset rejections."""

    intent = _intent_with_default_time_in_force(order_intent)
    side_normalized = str(intent.side or "").strip().lower()
    if is_effective_new_risk_gate_enabled(snapshot=get_cycle_snapshot()):
        admission = evaluate_cycle_new_risk_admission()
        if new_risk_buy_prohibited(admission):
            from quant_platform_kit.risk.account_new_risk_gate import is_proven_risk_reducing_order
            if not is_proven_risk_reducing_order(reduction_position, side_normalized, intent.quantity, pending_quantity=reduction_pending_quantity):
                return ExecutionReport(
                    symbol=str(intent.symbol or "").strip().upper(),
                    side=side_normalized,
                    quantity=float(intent.quantity or 0.0),
                    status="rejected",
                    raw_payload={
                        "detail": "account_new_risk_gate",
                        "reason_codes": list(admission.reason_codes),
                        "live_authority_granted": admission.live_authority_granted,
                    },
                )
    def submit_to_broker(order: OrderIntent) -> ExecutionReport:
        return _submit_order_intent(
            ib,
            order,
            account_id=account_id,
            wait_seconds=wait_seconds,
            stock_factory=_stock_factory_for_market(
                stock_factory,
                exchange=str(stock_exchange or "SMART").upper(),
                currency=str(stock_currency or "USD").upper(),
            ),
            option_factory=option_factory,
            combo_contract_factory=combo_contract_factory,
            combo_leg_factory=combo_leg_factory,
            market_order_factory=_market_order_factory_with_time_in_force(
                market_order_factory,
                time_in_force=intent.time_in_force or DEFAULT_TIME_IN_FORCE,
            ),
            limit_order_factory=limit_order_factory,
            # Last-moment authorization: QPK calls this after contract
            # qualification/order construction and immediately before
            # placeOrder, so a blocking qualification cannot carry a submit
            # across the regular-session close.
            pre_place_check=guard.require_open_now,
        )

    calendar_name = (
        market_calendar
        or (os.getenv("IBKR_MARKET_CALENDAR") or "").strip()
        or DEFAULT_MARKET_CALENDAR
    )
    timezone_name = (
        market_timezone
        or (os.getenv("IBKR_MARKET_TIMEZONE") or "").strip()
        or DEFAULT_MARKET_TIMEZONE
    )
    guard = SessionGuardedExecutionPort(
        _SubmitOrderAdapter(submit_to_broker),
        calendar_name=calendar_name,
        timezone_name=timezone_name,
    )
    return guard.submit_order(intent)
