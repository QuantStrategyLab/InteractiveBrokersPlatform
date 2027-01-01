"""Signed monthly book selection and mandatory reducing orders."""

from dataclasses import replace
from decimal import Decimal, ROUND_CEILING

from quant_platform_kit.common.models import OrderIntent
from quant_platform_kit.portfolio_book.weights import FULL_BOOK_DISTANCE
from quant_platform_kit.risk.whole_share import deviation_pp

from .v2_pilot_plan import _children, _core_weights, _orders, _shy_floor, _simplified_within_caps, _substitute, _transfer
from .v2_pilot_pricing import limit_price
from .v2_pilot_runtime import PilotPlan


def sized(snapshot, limits, funds):
    exposure = snapshot.risk.exposure
    held = Decimal(funds["held_cash"]) if funds else Decimal(0)
    held += max(Decimal(0), snapshot.risk.loss.day_net_flow_usd)
    base = min(limits.cap_record.max_capital, exposure.nav_usd - held)
    equity = exposure.nav_usd
    if snapshot.outside:
        equity = min(equity, snapshot.cash_usd + sum(
            qty * exposure.quotes[s].bid for s, qty in exposure.holdings.items()))
        base = min(base, equity - held)
    reserve = max(held, equity - limits.cap_record.max_capital)
    return replace(snapshot, sizing_nav=max(Decimal(0), base), held_cash=held,
                   available_settled_cash_usd=snapshot.available_settled_cash_usd - reserve)


def _allocation(weights, limits, off):
    table = limits.substitution_table
    core = _core_weights(weights, table)
    if limits.trend:
        _, core, _ = _transfer(core, core, off, _shy_floor(limits.trend))
    return _substitute(core, table)


def select_book(full, simple, snapshot, limits, off, saved):
    exposure = snapshot.risk.exposure
    prices = {s: limit_price(q) for s, q in exposure.quotes.items()}
    choices = {"full": _allocation(full, limits, off), "simplified": _allocation(simple, limits, off)}
    scores = {k: deviation_pp(snapshot.sizing_nav, w, prices) for k, w in choices.items()}
    # Shares round down, so a distance of 30 points is 15% more cash and never more risk than the target.
    # Whole shares farther from the full book mean the simplified one, never a month without purchases.
    # The distance only decides the choice. Later price moves do not stop the rest of the month's orders.
    eligible = [k for k, w in choices.items() if k in limits.books and _simplified_within_caps(w, limits)
                and (saved or k == "simplified" or scores[k] <= FULL_BOOK_DISTANCE)]
    choice = saved["choice"] if saved else next(iter(eligible), "skip")
    evidence = saved or dict(choice=choice, nav=str(snapshot.sizing_nav), tier=limits.risk_tier,
                             scores={k: str(v) for k, v in scores.items()},
                             prices={s: str(p) for s, p in prices.items()},
                             targets={k: {s: str(v) for s, v in w.items()} for k, w in choices.items()})
    return choices.get(choice, choices["full"]), choice in eligible, evidence


def _cash_sales(snapshot, limits):
    exposure = snapshot.risk.exposure
    held = exposure.holdings
    prices = {s: limit_price(exposure.quotes[s], "sell") for s in held}
    need = -snapshot.cash_usd
    if held.get("SHY"):
        need += limits.fee_buffer_usd
        return {"SHY": min(held["SHY"], (need / prices["SHY"]).to_integral_value(rounding=ROUND_CEILING))}
    total = sum(prices[s] * q for s, q in held.items())
    sales = {}
    for s, qty in sorted(held.items(), key=lambda item: -prices[item[0]] * item[1]):
        if need <= 0:
            break
        units = (need * qty / total + limits.fee_buffer_usd / prices[s]).to_integral_value(rounding=ROUND_CEILING)
        sales[s] = min(qty, units)
        need -= sales[s] * prices[s] - limits.fee_buffer_usd
        total -= qty * prices[s]
    return sales


def mandatory(snapshot, limits, history, lookup):
    exposure = snapshot.risk.exposure
    held = exposure.holdings
    if history["ended"]:
        sales = held
    elif snapshot.cash_usd < 0:
        sales = _cash_sales(snapshot, limits)
    elif history.get("trend_ended") and held.get("DBMF"):
        sales = {"DBMF": held["DBMF"]}
    else:
        return None
    orders = [OrderIntent(s, "sell", int(q), "limit", float(limit_price(exposure.quotes[s], "sell")), "DAY")
              for s, q in sales.items() if q]
    targets = dict.fromkeys(sorted(limits.allowed_symbols), Decimal(0))
    first = next(_children(orders, targets, exposure, limits, lookup), None)
    if not first:
        return PilotPlan({}, {}, True, (), (), rebalance=False, mandatory=True)
    return PilotPlan(targets, targets, True, (), (first,), mandatory=True)


def monthly(snapshot, limits, scaling, targets, eligible, lookup):
    exposure = replace(snapshot.risk.exposure, nav_usd=snapshot.sizing_nav)
    sized_book = replace(snapshot, risk=replace(snapshot.risk, exposure=exposure))
    orders = _orders(sized_book, limits, targets, limits.substitution_table, lookup)
    if not eligible or scaling.state.hold or exposure.observed_at >= limits.cap_record.valid_until:
        orders = tuple(o for o in orders if o.side == "sell")
    return PilotPlan(targets, targets, True, (), orders)
