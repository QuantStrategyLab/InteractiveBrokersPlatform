"""Read-only Stage A adapters for the frozen V2 weights and pilot day roll."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from types import MappingProxyType

from quant_platform_kit.common.models import OrderIntent
from quant_platform_kit.risk.capital_scaling import (
    CapitalScalingDecision,
    CapitalScalingState,
    RiskAction,
)
from quant_platform_kit.risk.pilot_execution_limits import (
    PilotExecutionLimits,
    PilotExposureFacts,
    PilotLimitError,
    PilotQuote,
    evaluate_pilot_targets,
    order_notional_bound,
    substitution_digest,
)
from quant_platform_kit.risk.pilot_live_cap import exact_decimal

from .v2_pilot_children import ChildLookup, PilotChild
from .v2_pilot_facts import PilotSnapshot
from .v2_pilot_pricing import limit_price
from .v2_pilot_runtime import PilotPlan

_ZERO = Decimal(0)
_FLOAT_EXCESS = Decimal("1e-12")
_TABLE = MappingProxyType({
    "QQQ": "QNDX", "GLD": "GLDM", "SPY": "SPYM",
    "QLD": "QLD", "SCHD": "SCHD", "XLK": "XLK", "IEF": "IEF", "SHY": "SHY",
})
_ALTERNATIVE = MappingProxyType({**_TABLE, "QQQ": "QQQM"})

SUBSTITUTION_DIGEST = substitution_digest(_TABLE)
QQQM_SUBSTITUTION_DIGEST = substitution_digest(_ALTERNATIVE)


@dataclass(frozen=True)
class V2Weights:
    """Original V2 validity and already scaled allocations on signal symbols."""

    full_target_weights: Mapping[str, Decimal | float]
    effective_target_weights: Mapping[str, Decimal | float]
    is_valid: bool
    reason_codes: tuple[str, ...]
    rebalance: bool = True
    used_simplified_fallback: bool = False


@dataclass(frozen=True)
class PilotScalingState:
    """OD-12 results persisted together by the pilot's last day roll."""

    state: CapitalScalingState
    action: RiskAction
    nav_s: float
    dd_eff_current: float
    drawdown: float
    within_budget: bool


def scaling_decision(row: PilotScalingState) -> CapitalScalingDecision:
    if not isinstance(row, PilotScalingState) or not isinstance(row.state, CapitalScalingState):
        raise ValueError("OD12_DECISION_UNAVAILABLE")
    if not isinstance(row.action, RiskAction) or type(row.within_budget) is not bool:
        raise ValueError("OD12_DECISION_UNAVAILABLE")
    if not (
        exact_decimal(row.nav_s, "nav_s") > 0
        and 0 < exact_decimal(row.dd_eff_current, "dd_eff_current") <= 1
        and 0 <= exact_decimal(row.drawdown, "drawdown") <= 1
    ):
        raise ValueError("OD12_DECISION_UNAVAILABLE")
    return CapitalScalingDecision(
        row.state, row.action, row.nav_s, row.dd_eff_current, row.drawdown, row.within_budget
    )


def build_scaling_reader(
    read_state: Callable[[], PilotScalingState],
) -> Callable[[], CapitalScalingDecision]:
    """Build once per cycle, with no shared cache or day-roll transition."""
    decision = scaling_decision(read_state())

    def read_scaling() -> CapitalScalingDecision:
        return decision

    return read_scaling


def signal_prices(
    snapshot: PilotSnapshot, table: Mapping[str, str], required: set[str],
) -> tuple[dict[str, float], tuple[str, ...]]:
    """Project the sizing prices back onto their approved signal symbols."""
    exposure = snapshot.risk.exposure
    held = {s for s, symbol in table.items() if symbol in exposure.holdings}
    prices = {}
    reasons = []
    for signal in sorted(required | held):
        symbol = table[signal]
        quote = exposure.quotes.get(symbol)
        if (not quote or quote.symbol != symbol or quote.ask is None
                or not quote.ask.is_finite() or quote.ask <= 0):
            reasons.append(f"INVALID_PRICE_{signal}")
        else:
            prices[signal] = float(limit_price(quote))
    return prices, tuple(reasons)


def _core_weights(
    weights: Mapping[str, Decimal | float], table: Mapping[str, str],
) -> Mapping[str, Decimal]:
    if "DBMF" in weights or not weights.keys() <= table.keys():
        raise PilotLimitError("PILOT_SYMBOL_NOT_ALLOWED")
    exact = {symbol: exact_decimal(weight, "weight") for symbol, weight in weights.items()}
    excess = sum(exact.values(), _ZERO) - 1
    if 0 < excess <= _FLOAT_EXCESS:
        # The policy adds floats. Their exact decimals can exceed 1 in the last digit, which the hard cap refuses.
        exact[max(exact, key=lambda symbol: (exact[symbol], table[symbol]))] -= excess
    return exact


def _substitute(weights: Mapping[str, Decimal], table: Mapping[str, str]) -> Mapping[str, Decimal]:
    merged = {}
    for symbol, weight in weights.items():
        target = table[symbol]
        merged[target] = merged[target] + weight if target in merged else weight
    return MappingProxyType(merged)


def _shy_floor(trend: Mapping[str, str | int]) -> Decimal:
    return Decimal(trend["shy_floor_bps"]) / 10_000


def _transfer(
    reference: Mapping[str, Decimal], targets: Mapping[str, Decimal], trend_off: bool, floor: Decimal,
) -> tuple[Mapping[str, Decimal], Mapping[str, Decimal], Decimal]:
    shy = targets.get("SHY", _ZERO)
    ceiling = Decimal("0.10")
    debit = _ZERO if trend_off else min(ceiling, max(_ZERO, min(shy, reference.get("SHY", _ZERO)) - floor))
    if not debit:
        return reference, targets, debit

    def split(weights):
        return {**weights, "SHY": weights["SHY"] - debit, "DBMF": debit}

    return split(reference), split(targets), debit


def _remaining(symbol: str, target: Decimal, exposure: PilotExposureFacts) -> Decimal:
    held = exact_decimal(exposure.holdings.get(symbol, _ZERO), "held")
    if held < 0 or held != held.to_integral_value():
        raise PilotLimitError("PILOT_FACTS_INCOMPLETE")
    delta = target - held
    side = "buy" if delta > 0 else "sell"
    remaining = abs(delta)
    for item in exposure.working:
        if item.symbol != symbol:
            continue
        if item.side != side or item.quantity <= 0 or item.quantity != item.quantity.to_integral_value():
            raise PilotLimitError("PILOT_TARGET_MISMATCH")
        remaining -= item.quantity
    if remaining < 0:
        raise PilotLimitError("PILOT_TARGET_MISMATCH")
    return remaining if delta > 0 else -remaining


def _order(
    symbol: str, weight: Decimal, exposure: PilotExposureFacts, limits: PilotExecutionLimits,
) -> OrderIntent | None:
    quote = exposure.quotes.get(symbol)
    if (
        not isinstance(quote, PilotQuote) or quote.symbol != symbol or quote.currency != "USD"
        or quote.source not in limits.allowed_quote_sources or quote.ask is None
        or not 0 < quote.bid <= quote.ask or not quote.ask.is_finite()
    ):
        raise PilotLimitError("PILOT_QUOTE_INVALID")
    nav, sizing = exposure.nav_usd, limit_price(quote)
    target = nav * weight // sizing
    delta = _remaining(symbol, target, exposure)
    band = _ZERO if symbol == "DBMF" and not weight else limits.no_trade_band_bps
    if abs(delta) * sizing * 10_000 <= nav * band:
        return None

    side = "buy" if delta > 0 else "sell"
    price = sizing if delta > 0 else limit_price(quote, side)
    mid = (quote.bid + quote.ask) / 2
    if abs(price - mid) * 10_000 > mid * limits.max_limit_deviation_bps:
        raise PilotLimitError("PILOT_LIMIT_DEVIATION")
    if exact_decimal(float(price), "price") != price:
        raise PilotLimitError("ORDER_INVALID")
    return OrderIntent(symbol, side, int(abs(delta)), "limit", float(price), "DAY")


def _buy_budget(snapshot: PilotSnapshot, limits: PilotExecutionLimits) -> Decimal:
    # collect_pilot_facts already reserves working buys, their fees, the
    # approved cash reserve and one new fee. Respect any tighter availability.
    working = snapshot.risk.exposure.working
    committed = sum((item.notional_bound for item in working if item.side == "buy"), _ZERO)
    gross = snapshot.settled_cash_usd - committed - limits.cash_reserve_usd
    after_fees = gross - (len(working) + 1) * limits.fee_buffer_usd
    return min(after_fees, snapshot.available_settled_cash_usd)


def _orders(
    snapshot: PilotSnapshot, limits: PilotExecutionLimits, targets: Mapping[str, Decimal],
    table: Mapping[str, str], lookup: ChildLookup | None,
) -> tuple[OrderIntent, ...]:
    exposure = snapshot.risk.exposure
    symbols = targets.keys() | exposure.holdings.keys() | {item.symbol for item in exposure.working}
    if not symbols <= limits.allowed_symbols or not symbols <= set(table.values()):
        raise PilotLimitError("PILOT_SYMBOL_NOT_ALLOWED")
    if exposure.nav_usd <= 0 or not exposure.reconciled:
        raise PilotLimitError("PILOT_FACTS_INCOMPLETE")
    controls = (limits.cash_reserve_usd, limits.fee_buffer_usd, limits.no_trade_band_bps)
    if not all(isinstance(v, Decimal) and v.is_finite() and v >= 0 for v in controls):
        raise PilotLimitError("PILOT_APPROVAL_INVALID")

    deltas = []
    for symbol in sorted(symbols):
        order = _order(symbol, targets.get(symbol, _ZERO), exposure, limits)
        if order is not None:
            deltas.append(order)

    deltas.sort(key=lambda item: item.side == "buy")
    candidates = _children(deltas, targets, exposure, limits, lookup)
    affordable = _budget_orders(snapshot, limits, candidates)
    if lookup is None:
        return tuple(affordable)
    first = next(affordable, None)
    return (first,) if first is not None else ()


def child_cap(exposure, limits):
    cap = limits.max_order_notional_usd
    if limits.books or limits.trend:
        used = exposure.filled_turnover_usd + sum(row.notional_bound for row in exposure.working)
        cap = min(cap, max(_ZERO, limits.max_daily_turnover_usd - used))
    return cap


def _children(
    deltas: Iterable[OrderIntent], targets: Mapping[str, Decimal], exposure: PilotExposureFacts,
    limits: PilotExecutionLimits, lookup: ChildLookup | None,
) -> Iterator[OrderIntent]:
    for order in deltas:
        child = lookup(order.symbol, order.side, targets) if lookup else PilotChild()
        if child is None:
            continue
        quote = exposure.quotes[order.symbol]
        size = child.size(order, Decimal(order.quantity), quote, child_cap(exposure, limits))
        if size > 0:
            yield replace(order, quantity=size)


def _budget_orders(
    snapshot: PilotSnapshot, limits: PilotExecutionLimits, candidates: Iterable[OrderIntent],
) -> Iterator[OrderIntent]:
    exposure = snapshot.risk.exposure
    budget = _buy_budget(snapshot, limits)
    for order in candidates:
        # Never spend sale proceeds or shrink a child to fit the cash budget.
        if order.side == "buy":
            cost = order_notional_bound(order, quote=exposure.quotes[order.symbol])
            if cost > budget:
                continue
            budget -= cost
        yield order
        budget -= limits.fee_buffer_usd


def _simplified_within_caps(targets: Mapping[str, Decimal], limits: PilotExecutionLimits) -> bool:
    if not targets:
        return False
    total_nominal = _ZERO
    total_effective = _ZERO
    for symbol, weight in targets.items():
        if symbol not in limits.allowed_symbols:
            return False
        cap = limits.nominal_caps.get(symbol)
        leverage = limits.product_leverage_factors.get(symbol)
        if cap is None or leverage is None or weight < _ZERO or weight > cap:
            return False
        total_nominal += weight
        total_effective += weight * leverage
    return (
        total_nominal <= limits.total_nominal_exposure_cap
        and total_effective <= limits.total_effective_exposure_cap
    )


def _allocate(inputs, full, effective, limits, table, trend, trend_off):
    reference, allocation = full, effective
    if inputs.used_simplified_fallback:
        if not _simplified_within_caps(_substitute(effective, table), limits):
            return PilotPlan(_substitute(full, table), _substitute(effective, table),
                             False, ("PILOT_TARGET_LIMIT",), ())
        reference = effective
    if trend:
        floor = _shy_floor(limits.trend)
        reference, allocation, debit = _transfer(reference, effective, trend_off, floor)
    reference_targets = _substitute(reference, table)
    targets = _substitute(allocation, table)
    if trend:
        shy = effective.get("SHY", _ZERO)
        if (sum(full.values()) > 1 or targets.get("DBMF", _ZERO) != debit
                or targets.get("SHY", _ZERO) != shy - debit or shy - debit < min(shy, floor)
                or not _simplified_within_caps(targets, limits)):
            return PilotPlan(reference_targets, targets, False, ("PILOT_TARGET_LIMIT",), ())
    return reference_targets, targets


def build_pilot_planner(
    read_weights: Callable[[date, CapitalScalingDecision, PilotSnapshot], V2Weights], *, trend_off: bool = False,
):
    """Bind the adapter table to the cycle's verified limits before reading signals."""
    def plan(
        signal_date: date, snapshot: PilotSnapshot, limits: PilotExecutionLimits,
        scaling: CapitalScalingDecision, lookup: ChildLookup | None = None,
    ) -> PilotPlan:
        trend = limits.trend is not None
        table = _ALTERNATIVE if limits.substitution_table.get("QQQ") == "QQQM" else _TABLE
        if trend:
            table = {**table, "DBMF": "DBMF"}
        if table != limits.substitution_table or substitution_digest(table) != limits.substitution_digest:
            raise PilotLimitError("PILOT_APPROVAL_INVALID")
        inputs = read_weights(signal_date, scaling, snapshot)
        full = _core_weights(inputs.full_target_weights, table)
        effective = _core_weights(inputs.effective_target_weights, table)
        if inputs.is_valid is not True or inputs.reason_codes:
            return PilotPlan(_substitute(full, table), _substitute(effective, table),
                             inputs.is_valid, inputs.reason_codes, ())
        if not inputs.rebalance:
            if full or effective:
                raise PilotLimitError("PILOT_TARGET_MISMATCH")
            return PilotPlan({}, {}, True, (), (), rebalance=False)
        if scaling.state.hold or scaling.lambda_eff is None:
            return PilotPlan({}, {}, False, ("OD12_NO_NEW_RISK",), ())
        if not any(effective.values()):
            return PilotPlan(_substitute(full, table), _substitute(effective, table),
                             False, ("PILOT_ALL_ZERO_TARGETS",), ())
        result = _allocate(inputs, full, effective, limits, table, trend, trend_off)
        if isinstance(result, PilotPlan):
            return result
        reference_targets, targets = result
        decision = evaluate_pilot_targets(
            targets=targets, frozen_targets=reference_targets, is_valid=inputs.is_valid,
            reason_codes=inputs.reason_codes, target_id=limits.target_id,
            risk_tier=limits.risk_tier, limits=limits, now=snapshot.risk.exposure.observed_at,
        )
        if not decision.allowed:
            return PilotPlan(_substitute(full, table), targets, False, decision.reasons, ())
        orders = _orders(snapshot, limits, targets, table, lookup)
        return PilotPlan(reference_targets, targets, True, (), orders)

    return plan
