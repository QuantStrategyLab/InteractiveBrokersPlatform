"""Call-local pilot inputs and the decision checked again at the broker write."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import TYPE_CHECKING

from quant_platform_kit.common.models import OrderIntent
from quant_platform_kit.common.pilot_reservations import PilotRiskState, reducing_sell
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardRejected
from quant_platform_kit.risk.capital_scaling import CapitalScalingDecision
from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError
from quant_platform_kit.risk.pilot_live_cap import exact_decimal

from .v2_pilot_children import PilotChild, next_child
from .v2_pilot_pricing import limit_price
from .v2_pilot_runtime import PilotPlan, _require
from .v2_pilot_signals import PilotSignals

if TYPE_CHECKING:
    from .v2_pilot_live_factory import _PilotCycle


class PilotPlanning:
    """Freeze child proofs under the account lease before writing an opportunity marker."""

    def __init__(self, cycle: _PilotCycle, signal_date: date):
        self.cycle = cycle
        self.signal_date = signal_date
        self.prefix = cycle._marker_prefix(signal_date)
        r = cycle.r
        provider = getattr(r.plan, "__self__", None)
        if isinstance(provider, PilotSignals):
            _require(r.build_scaling_reader == provider.build_scaling_reader)
            _require(provider.uri == r.namespace.signal_state and provider.registration_sha256 == r.registration_sha256)
            provider = provider.bind(signal_date, cycle.risk)
            cycle.read_scaling = provider.build_scaling_reader()
            self.planner = provider.plan
        else:
            cycle.read_scaling = r.build_scaling_reader()
            self.planner = r.plan
        cycle.scaling = cycle.read_scaling()
        _require(isinstance(cycle.scaling, CapitalScalingDecision), "OD12_NO_NEW_RISK")
        self.children: dict[tuple[str, str, str], PilotChild | None] = {}

    def lookup(self, symbol, side, targets):
        c = self.cycle
        intent = c._intent(self.signal_date, targets)
        key = symbol, side, intent
        if key not in self.children:
            self.children[key] = next_child(
                c.risk.session, f"{self.prefix}/{symbol}", symbol, side, intent, c.child_alerts, c.settlement,
            )
        return self.children[key]

    def plan(self) -> PilotPlan:
        c = self.cycle
        return self.planner(self.signal_date, c.current, c.limits, c.scaling, self.lookup)

    def prefetch(self, plan: PilotPlan) -> None:
        exposure = self.cycle.current.risk.exposure
        symbols = plan.targets.keys() | exposure.holdings.keys() | {p.symbol for p in exposure.working}
        for symbol in sorted(symbols):
            if symbol in plan.targets:
                self.lookup(symbol, "buy", plan.targets)
            if symbol in exposure.holdings:
                self.lookup(symbol, "sell", plan.targets)

    def freeze(self, plan: PilotPlan, order: OrderIntent) -> None:
        self.prefetch(plan)
        self.targets = dict(plan.targets)
        self.frozen_targets = dict(plan.frozen_targets)
        # The first ordinary prepare capped the remaining shares before creating /1.
        intent = self.cycle._intent(self.signal_date, plan.targets)
        self.children[order.symbol, order.side, intent] = self.cycle.child

    def _local_child(self, symbol, side, targets):
        key = symbol, side, self.cycle._intent(self.signal_date, targets)
        _require(key in self.children, "PILOT_QUOTE_CHANGED")
        return self.children[key]

    def first(self, plan: PilotPlan, state: PilotRiskState, *, bound: bool) -> tuple[OrderIntent, PilotChild] | None:
        c = self.cycle
        orders = list(plan.orders)
        if state.daily_latched_at or state.max_loss_latched_at:
            pending = tuple(p for p in state.pending if not bound or p.reservation_id != c.risk.reservation_id)
            orders.sort(key=lambda item: not reducing_sell(item, c.current.risk, pending))
        lookup = self._local_child if bound else self.lookup
        for order in orders:
            child = lookup(order.symbol, order.side, plan.targets)
            if child is not None:
                return order, child
        return None

    def prepare_final(self, state):
        provider = getattr(self.planner, "__self__", None)
        if isinstance(provider, PilotSignals) and (self.cycle.limits.books or self.cycle.limits.trend):
            self.planner = replace(provider, verified=(state, provider._load())).plan

    def confirm(self, order: OrderIntent, state: PilotRiskState) -> None:
        c = self.cycle
        if c.smoke_order is not None and order.side == "buy":
            quote = c.current.risk.exposure.quotes[order.symbol]
            _require(quote.ask is not None and limit_price(quote) <= exact_decimal(order.limit_price, "price"),
                     "PILOT_QUOTE_CHANGED")
        try:
            plan = self.planner(self.signal_date, c.current, c.limits, c.scaling, self._local_child)
        except PilotLimitError as exc:
            raise SessionGuardRejected(exc.code) from exc
        _require(plan.is_valid is True and plan.rebalance and not plan.reason_codes and bool(plan.orders)
                 and plan.targets == self.targets and plan.frozen_targets == self.frozen_targets,
                 "PILOT_QUOTE_CHANGED")
        selected = self.first(plan, state, bound=True)
        if selected is None:
            raise SessionGuardRejected("PILOT_QUOTE_CHANGED")
        first, _ = selected
        _require((first.symbol, first.side) == (order.symbol, order.side), "PILOT_QUOTE_CHANGED")
        quantity = 1 if c.smoke_order is not None else first.quantity
        _require(quantity == order.quantity, "PILOT_TARGET_MISMATCH")
