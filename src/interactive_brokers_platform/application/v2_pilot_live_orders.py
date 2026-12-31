"""Order checks and broker dispatch for the guarded pilot cycle."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from functools import partial
import math
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from ib_insync import OrderStatus, Stock
from quant_platform_kit.common.execution_state import AccountSubmissionError
from quant_platform_kit.common.models import ExecutionReport, OrderIntent
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_reservations import PilotRiskState, blocking
from quant_platform_kit.common.runtime_control_client import DEFAULT_TIMEOUT_SECONDS, PilotControlRejected
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardedExecutionPort, SessionGuardRejected
from quant_platform_kit.ibkr.execution import submit_order_intent
from quant_platform_kit.risk.capital_scaling import CapitalScalingDecision
from quant_platform_kit.risk.central_halt import evaluate_central_halt
from quant_platform_kit.risk.fuse_readback_store import PilotFuseRejected, require_pilot_fuse
from quant_platform_kit.risk.pilot_execution_limits import (
    PilotExposureFacts, PilotLimitError, PilotQuote, evaluate_symbol_exposure, order_notional_bound, permits,
)
from quant_platform_kit.risk.pilot_live_cap import exact_decimal

from ._execution_settled_cash import _CASH_CAP_TAGS, _SETTLED_TAGS, _settled_amount
from .v2_pilot_broker_reads import load_read_only_open_trades
from .order_settlement import track_submission
from .v2_pilot_children import CANCEL_OUTCOME
from .v2_pilot_automatic import _cash_sales
from .v2_pilot_facts import _number, _positions, _shares
from .v2_pilot_live_outcomes import _OPEN, _REVIEW, _identity
from .v2_pilot_market import PLACEMENT_CLOSED
from .v2_pilot_plan import child_cap
from .v2_pilot_settlement import _lock_reasons
from .v2_pilot_pricing import limit_price
from .v2_pilot_quotes import check_contract, contract_pin, qualify_pinned
from .v2_pilot_runtime import _require
from .v2_pilot_rehearsal import PilotChecks, public_reason
from .v2_pilot_trade_evidence import check, exposure_checks
from .v2_pre_submit_guard import V2PreSubmitBlocked

if TYPE_CHECKING:
    from .v2_pilot_live_factory import _PilotCycle


def prepare_order(cycle: _PilotCycle, order: OrderIntent) -> OrderIntent:
    check_order(cycle, order, bound=False)
    status = cycle.reconciliation.orders
    _require(status == "matched", _OPEN if status == "open" else _REVIEW)
    price = exact_decimal(order.limit_price, "price")
    _require(price == Decimal(str(float(price))), "ORDER_INVALID")
    prepared = replace(order, account_id=cycle.config.account_id, quantity=int(order.quantity), limit_price=float(price))
    cycle.pin = contract_pin(cycle.limits, order.symbol)
    try:
        cycle.contract = qualify_pinned(cycle.r.ib, order.symbol, cycle.pin)
    except PilotLimitError:
        raise SessionGuardRejected("PILOT_CONTRACT_INVALID") from None
    if order is cycle.smoke_order:
        cycle.smoke_order = prepared
    return prepared


def check_order(cycle: _PilotCycle, order: OrderIntent, *, bound: bool) -> PilotRiskState:
    state = cycle.risk.read_state()
    _check_exposure(cycle, order, state, cycle.current.risk.exposure, cycle.r.now(), bound=bound)
    return state


def _check_exposure(
    cycle: _PilotCycle, order: OrderIntent, state: PilotRiskState, exposure: PilotExposureFacts,
    now: datetime, *, bound: bool,
) -> None:
    limits = cycle.limits
    uncovered = [p.order for p in state.pending if p.working is None
                 and not (bound and p.reservation_id == cycle.risk.reservation_id)]
    decision = evaluate_symbol_exposure(
        order=order, facts=exposure, pending=uncovered, limits=limits, now=now,
    )
    checks = cycle.trade.checks
    exposure_checks(checks, decision, limits)
    if not decision.allowed or decision.notional_bound is None:
        raise PilotCapRejected(*decision.reasons)
    quote = exposure.quotes[order.symbol]
    price = exact_decimal(order.limit_price, "price")
    if quote.ask is None:
        raise SessionGuardRejected("PILOT_QUOTE_INVALID")
    mid = (quote.bid + quote.ask) / 2
    # Keep both sides of the cross-multiplied comparison without dividing or rounding.
    deviation, limit = abs(price - mid) * 10000, mid * limits.max_limit_deviation_bps
    allowed = deviation <= limit
    checks.limit_deviation = check(deviation, limit, allowed)
    _require(allowed, "PILOT_LIMIT_DEVIATION")
    symbol = order.symbol
    nav = cycle.current.sizing_nav if limits.books else exposure.nav_usd
    target = nav * cycle.weights.get(symbol, Decimal(0)) // limit_price(quote)
    held = exposure.holdings.get(symbol, Decimal(0))
    remaining = target - held if order.side == "buy" else held - target
    # Unfilled orders consume room on their own side. Never assume an opposite fill.
    for pending in (*exposure.working, *uncovered):
        if pending.symbol == symbol:
            _require(pending.side == order.side, "PILOT_TARGET_MISMATCH")
            remaining -= pending.quantity
    if getattr(cycle, "mandatory", False):
        remaining = _sale_quantity(cycle, order, state, remaining)
    _check_quantity(cycle, order, remaining, quote, bound=bound)
    _check_funding(cycle, order, uncovered, decision.notional_bound)
    if bound:
        item = next(p for p in state.pending if p.reservation_id == cycle.risk.reservation_id)
        if cycle.smoke_order is not None:
            _check_smoke_binding(cycle, item, cycle.smoke_order)
        _require(decision.notional_bound <= item.order.notional_bound, "PILOT_RESERVATION_EXCEEDED")


def _sale_quantity(cycle, order, state, remaining):
    _require(order.side == "sell" and order.quantity <= remaining, "NOT_A_REDUCTION")
    if state.history and not state.history["ended"] and cycle.current.cash_usd < 0:
        remaining = min(remaining, _cash_sales(cycle.current, cycle.limits).get(order.symbol, Decimal(0)))
    return remaining


def _check_funding(cycle: _PilotCycle, order: OrderIntent, uncovered, notional: Decimal) -> None:
    facts, limits, checks = cycle.current.risk, cycle.limits, cycle.trade.checks
    buys = sum((p.notional_bound for p in uncovered if p.side == "buy"), Decimal(0))
    if order.side == "buy":
        buys += notional
        required, available = buys + len(uncovered) * limits.fee_buffer_usd, cycle.current.available_settled_cash_usd
        allowed = required <= available
        checks.settled_cash_usd = check(required, available, allowed)
        _require(allowed, "PILOT_SETTLED_CASH")
    capital = exact_decimal(facts.account.deployed_capital, "capital") + buys
    ceiling = cycle.current.sizing_nav if limits.books else limits.cap_record.max_capital
    allowed = capital <= ceiling or bool(limits.books and order.side == "sell")
    checks.capital_usd = check(capital, ceiling, allowed)
    _require(allowed, "PILOT_CAP_LIMIT")


def _check_quantity(
    cycle: _PilotCycle, order: OrderIntent, remaining: Decimal, quote: PilotQuote, *, bound: bool,
) -> None:
    smoke = cycle.smoke_order
    if smoke is None:
        if not bound and cycle.child.seq == 1:
            cycle.child = replace(cycle.child, remaining=int(remaining))
        size = cycle.child.size(order, remaining, quote, child_cap(cycle.current.risk.exposure, cycle.limits))
        _require(order.quantity == size, "PILOT_TARGET_MISMATCH")
        return
    # QPK deep-copies the selected intent before dispatch. A metadata flag alone grants no exception.
    selected = order == smoke if bound else order is smoke
    _require(selected and order.side == "buy" and order.quantity == 1 <= remaining, "PILOT_TARGET_MISMATCH")


def _check_smoke_binding(cycle: _PilotCycle, item: Any, smoke: OrderIntent) -> None:
    grant = cycle.risk.grant
    _require(item.attempt_id == grant.attempt_id and item.intent_id == grant.intent_id
             and item.order_sha256 == grant.order_sha256 == cycle.risk.session._order(smoke)[0],
             "PILOT_TARGET_MISMATCH")


def final_check(cycle: _PilotCycle, order: OrderIntent) -> None:
    r = cycle.r
    cycle.trade.decision.final = PilotChecks()
    _require(r.approved() == cycle.config)
    cycle.current = cycle._snapshot_once()
    facts = cycle.current.risk
    if cycle.current.unreported:
        cycle.risk.hold_pilot_observation(facts=facts)
        raise SessionGuardRejected("PILOT_FACTS_INCOMPLETE")
    if order.side == "sell":
        bound = order_notional_bound(order, quote=facts.exposure.quotes[order.symbol])
        if bound > cycle.risk.reserved_bound:
            cycle.risk.hold_pilot_observation(facts=facts)
            raise SessionGuardRejected("PILOT_RESERVATION_EXCEEDED")
    cycle.risk.require_bound(reservation_id=cycle.risk.reservation_id, grant=cycle.risk.grant, facts=facts)


def _final_book(cycle, order):
    ib = cycle.r.ib
    _require(not load_read_only_open_trades(ib), _OPEN)
    timeout, errors = ib.RequestTimeout, ib.RaiseRequestErrors
    try:
        ib.RequestTimeout, ib.RaiseRequestErrors = min(timeout or 10, 10), True
        positions = _positions(ib.reqPositions(), cycle.config, cycle.r.now())
    finally:
        ib.RequestTimeout, ib.RaiseRequestErrors = timeout, errors
    held = {s: q for s, (q, _) in positions.items() if s in cycle.limits.allowed_symbols}
    _require(held == cycle.current.risk.exposure.holdings, "PILOT_TARGET_MISMATCH")
    if order.side == "sell":
        _require(order.quantity <= held.get(order.symbol, 0), "NOT_A_REDUCTION")
    try:
        return {s: cycle.read_quote(s) for s in sorted(cycle.limits.allowed_symbols)}
    except PilotLimitError as exc:
        raise SessionGuardRejected(exc.code) from exc


def _final_risk(cycle, state, order):
    _require(cycle.risk.active_limits(state) == cycle.limits, "PILOT_APPROVAL_INVALID")
    if reasons := blocking(_lock_reasons(state), order.side == "sell"):
        raise PilotCapRejected(*reasons)
    cycle.risk._action(state, order)


def _final_quotes(cycle, now, read_quote):
    recheck = cycle.market.recheck_quotes
    if recheck is None:
        raise SessionGuardRejected("PILOT_CLOCK_INVALID")
    try:
        quotes = recheck(now, read_quote)
    except PilotLimitError as exc:
        raise SessionGuardRejected(exc.code) from exc
    cycle.current = cycle.current.with_quotes(quotes)
    return quotes


def _exclude_outside(cycle, quotes):
    if cycle.limits.books and cycle.current.outside:
        exposure = cycle.current.risk.exposure
        assets = sum(qty * quotes[s].bid for s, qty in exposure.holdings.items())
        limit = max(Decimal(0), assets + cycle.current.cash_usd - cycle.current.held_cash)
        cycle.current = replace(cycle.current, sizing_nav=min(cycle.current.sizing_nav, limit))


def _authorize_place(cycle: _PilotCycle, order: OrderIntent, *, retry=False) -> PilotRiskState:
    """A new unit peak requires a write, then a fresh admission pass."""
    r, facts, checks = cycle.r, cycle.current.risk, cycle.trade.checks
    state = check_order(cycle, order, bound=True)
    cycle.planning.prepare_final(state)
    scaling = cycle.read_scaling()
    _require(isinstance(scaling, CapitalScalingDecision) and (not scaling.state.hold or order.side == "sell" and cycle.limits.books)
             and scaling.lambda_eff == cycle.scaling.lambda_eff and scaling.action == cycle.scaling.action
             and scaling.new_money_to_risk == cycle.scaling.new_money_to_risk, "OD12_DECISION_CHANGED")
    opt_in = cycle.limits.books or cycle.limits.trend
    # The slow broker reads come first, so that a halt, stop or lost permit
    # that arrives while they run is still seen by every check below.
    read_quote = _final_book(cycle, order).__getitem__ if opt_in else cycle.read_quote
    cycle.fuse = cycle.read_fuse()

    def require_open_and_authorized() -> None:
        if opt_in or r.control_env is None:
            cycle.session_port.require_open_now()
            cycle.risk.session.require_writer_authority()
            cycle.permit = cycle.control()
            return
        try:
            cycle.risk.session.require_writer_authority()
        except AccountSubmissionError as exc:
            raise SessionGuardRejected("PILOT_WRITER_AUTHORITY_UNAVAILABLE") from exc
        cycle.permit = cycle.control()
        cycle.session_port.require_open_now()

    now = cycle.port.require_final_health(order, require_open_and_authorized)
    require_pilot_fuse(evidence=cycle.fuse, trade_date=cycle.day, now=now, reduction=order.side == "sell")
    _require(abs(now - cycle.permit.as_of) <= timedelta(seconds=DEFAULT_TIMEOUT_SECONDS),
             "PILOT_CONTROL_UNAVAILABLE")
    _require(permits(cycle.limits, now, reduction=order.side == "sell"))
    age = (now - facts.account.observed_at).total_seconds()
    fresh = 0 <= age <= cycle.limits.max_facts_age_seconds
    checks.facts_age_seconds = check(age, cycle.limits.max_facts_age_seconds, fresh)
    _require(fresh, "FACTS_STALE")
    try:
        check_contract(cycle.contract, order.symbol, cycle.pin)
    except PilotLimitError:
        raise SessionGuardRejected("PILOT_CONTRACT_INVALID") from None
    quotes = _final_quotes(cycle, now, read_quote)
    if cycle.limits.trend:
        marked = replace(facts, exposure=replace(facts.exposure, quotes=quotes, observed_at=now))
        if cycle.risk.sync_trend(state, marked):
            _require(not retry, "PILOT_QUOTE_CHANGED")
            return _authorize_place(cycle, order, retry=True)
    if cycle.limits.books or cycle.limits.trend:
        _final_risk(cycle, state, order)
    _exclude_outside(cycle, quotes)
    _check_exposure(cycle, order, state, cycle.current.risk.exposure, now, bound=True)
    cycle.planning.confirm(order, state)
    cycle.market = replace(cycle.market, quotes=quotes)
    cycle.checked_at = now
    return state


def check_cancel_stops(cycle: _PilotCycle) -> None:
    permit = cycle.control()
    r = cycle.r
    try:
        marker = r.read_halt()
    except Exception:
        raise SessionGuardRejected("CENTRAL_HALT_LOAD_FAILED") from None
    try:
        halt = evaluate_central_halt(
            marker, now=r.now(), max_age=r.guard.halt_max_age, clock_skew=r.guard.halt_clock_skew,
        )
    except Exception:
        raise SessionGuardRejected("CENTRAL_HALT_EVALUATION_FAILED") from None
    _require(not halt.halted, f"CENTRAL_HALT:{halt.reason}")
    if r.control_env is not None:
        _require(abs(r.now() - permit.as_of) <= timedelta(seconds=DEFAULT_TIMEOUT_SECONDS),
                 "PILOT_CONTROL_UNAVAILABLE")


def final_cancel(cycle: _PilotCycle, aid: str, close: datetime) -> None:
    """The create-only cancellation claim survives a refusal. Never replay it."""
    r = cycle.r
    if r.control_env is None:
        _require(r.now() < close, "FUSE_SESSION_BLOCKED")
        return
    try:
        cycle.risk.session.require_writer_authority()
        check_cancel_stops(cycle)
        SessionGuardedExecutionPort(cycle, now=r.now).require_open_now()
        _require(r.now() < close, "FUSE_SESSION_BLOCKED")
    except (PilotControlRejected, SessionGuardRejected, AccountSubmissionError) as exc:
        cycle.trade.decision.outcome = "NotSent"
        reason = "PILOT_WRITER_AUTHORITY_UNAVAILABLE" if isinstance(exc, AccountSubmissionError) else exc.reason
        cycle.settlement._create(aid, CANCEL_OUTCOME, {"outcome": "not_sent", "reason": public_reason(reason)})
        raise


def _ack_totals(executions) -> dict[str, Any]:
    """Bind the exact gross to the receipt's distinct execution IDs, even before commissions arrive."""
    fills = {}
    for ex in executions:
        quantity, price = _shares(ex.shares), _number(ex.price)
        if quantity <= 0 or price <= 0 or fills.setdefault(ex.execId, (quantity, price)) != (quantity, price):
            raise ValueError(_REVIEW)
    return {
        "execution_ids": sorted(fills),
        "executions": {eid: {"quantity": str(q), "price": str(price)} for eid, (q, price) in fills.items()},
        "filled_quantity": str(sum(q for q, _ in fills.values())),
        "filled_notional_usd": str(sum(q * price for q, price in fills.values())),
    }


def _place(cycle: _PilotCycle, contract, broker_order):
    r = cycle.r
    attempt_id = cycle.risk.grant.attempt_id
    broker_order.orderRef = attempt_id
    trade = None
    acknowledged_at = None
    try:
        cycle.trade.smoke = cycle.smoke_order is not None
        cycle.submitted += 1
        cycle.trade.place_calls = cycle.submitted
        trade = r.ib.placeOrder(contract, broker_order)
        cycle._await_ack(trade)
        acknowledged_at = r.now().isoformat()
    finally:
        # Persist before report normalization or order binding can fail.
        # Even a timeout has an explicit empty receipt. A missing write
        # must never be mistaken for one on restart.
        submitted = trade.order if trade is not None else broker_order
        status = getattr(trade, "orderStatus", None)
        # The SDK seeds only the order ID. An error callback can change the
        # status to Cancelled without ever receiving a scoped broker identity.
        if isinstance(status, OrderStatus) and status == OrderStatus(orderId=submitted.orderId, status=status.status):
            status = None
        executions = [f.execution for f in getattr(trade, "fills", ())]
        cycle.settlement._create(attempt_id, "pilot_ack", {
            **({"acknowledged_at": acknowledged_at} if acknowledged_at else {}),
            "account": submitted.account, "order_ref": submitted.orderRef,
            "identities": [list(_identity(row)) for row in (submitted, status, *executions) if row is not None],
            **_ack_totals(executions),
        })
    if trade is None or getattr(trade.orderStatus, "filled", None) is None:
        raise ValueError(_REVIEW)
    return trade


def _check_updates(cycle, order, state, initial, updates):
    snap = cycle.current
    facts, loss = snap.risk, snap.risk.loss
    cash = min(snap.settled_cash_usd, snap.cash_usd) if cycle.limits.books else snap.settled_cash_usd
    low, nav = cash, loss.nav_usd
    realized, unrealized = facts.account.realized_pnl, facts.account.unrealized_pnl
    worst = realized, unrealized
    valid = True
    for tag, value in updates:
        try:
            if tag in _SETTLED_TAGS | _CASH_CAP_TAGS:
                amount = _settled_amount(tag, value) if tag in _SETTLED_TAGS else _number(value)
                valid &= amount is not None
                low = min(low, amount) if amount is not None else low
            elif tag in ("NetLiquidation", "NetLiquidationByCurrency"):
                nav = min(nav, _number(value))
            elif tag == "RealizedPnL":
                realized = facts.account.realized_pnl + (_number(value) - initial[tag])
            elif tag == "UnrealizedPnL":
                unrealized = facts.account.unrealized_pnl + (_number(value) - initial[tag])
            worst = min(worst, (realized, unrealized), key=sum)
        except (ArithmeticError, ValueError):
            valid = False
    loss = replace(loss, nav_usd=nav, realized_pnl_since_start=worst[0], unrealized_pnl_since_start=worst[1])
    account = replace(facts.account, realized_pnl=worst[0], unrealized_pnl=worst[1])
    updated = replace(facts, loss=loss, account=account, exposure=replace(facts.exposure, nav_usd=nav))
    now = cycle.r.now()
    decision, _, _ = cycle.risk._evaluate_loss(updated, now, state)
    if state is None or decision.reasons:
        cycle.risk.hold_pilot_observation(facts=updated)
        if state is not None:
            raise PilotCapRejected(*decision.reasons)
        return
    _require(valid, "PILOT_FACTS_INCOMPLETE")
    sizing = min(snap.sizing_nav, nav - snap.held_cash) if cycle.limits.books else None
    cycle.current = replace(snap, risk=updated, sizing_nav=sizing,
                            available_settled_cash_usd=snap.available_settled_cash_usd - (cash - low))
    _check_exposure(cycle, order, state, updated.exposure, now, bound=True)


def _last_check(cycle, order):
    r, state, initial, updates = cycle.r, None, {}, []

    def observe(row):
        if row.account == cycle.config.account_id and row.currency == "USD" and not row.modelCode:
            updates.append((row.tag.removeprefix("$LEDGER-"), row.value))

    def watch(values):
        initial.update(values)
        r.ib.accountValueEvent.connect(observe)

    cycle.after_download = watch if order.side == "buy" else None
    try:
        cycle._final(order)
        state = _authorize_place(cycle, order)
        now = r.now()
        _require(not cycle.market.placement_closed(now), PLACEMENT_CLOSED)
        _require(permits(cycle.limits, now, reduction=order.side == "sell"))
    finally:
        if initial:
            r.ib.accountValueEvent.disconnect(observe)
        if updates and not cycle.trade.observation_pending:
            _check_updates(cycle, order, state, initial, updates)


def submit_reserved(cycle: _PilotCycle, order: OrderIntent) -> ExecutionReport:
    """Called only inside QPK dispatch, with the exact reserved intent."""
    r = cycle.r
    contract = cycle.contract

    def qualified(candidate: Stock) -> list[Stock]:
        _require(candidate is contract and contract.symbol == order.symbol, "PILOT_CONTRACT_INVALID")
        return [contract]

    def pre_place() -> None:
        decision = cycle.trade.decision
        try:
            _last_check(cycle, order)
            decision.final_check_completed = True
        except SessionGuardRejected as exc:
            decision.final_check_reasons = (public_reason(exc.reason),)
            raise
        except AccountSubmissionError:
            decision.final_check_reasons = ("PILOT_WRITER_AUTHORITY_UNAVAILABLE",)
            raise
        except PilotCapRejected as exc:
            decision.final_check_reasons = tuple(public_reason(reason) for reason in exc.reasons)
            raise SessionGuardRejected(exc.reasons[0]) from exc
        except (PilotControlRejected, PilotFuseRejected) as exc:
            decision.final_check_reasons = (public_reason(exc.reason),)
            raise SessionGuardRejected(exc.reason) from exc
        except V2PreSubmitBlocked as exc:
            decision.final_check_reasons = (public_reason(exc.reason_codes[0]),)
            raise SessionGuardRejected(exc.reason_codes[0]) from exc
        except Exception as exc:
            decision.final_check_reasons = ("PILOT_FACTS_INCOMPLETE",)
            raise SessionGuardRejected("PILOT_FACTS_INCOMPLETE") from exc

    def submit(ib: Any) -> ExecutionReport:
        report = submit_order_intent(
            SimpleNamespace(qualifyContracts=qualified, placeOrder=ib.placeOrder), order,
            account_id=cycle.config.account_id, wait_seconds=0, stock_factory=lambda *_: contract, pre_place_check=pre_place,
        )
        if report.average_fill_price is not None and not math.isfinite(report.average_fill_price):
            return replace(report, average_fill_price=None)
        return report

    before = cycle.submitted
    try:
        report = track_submission(
            SimpleNamespace(client=r.ib.client, placeOrder=partial(_place, cycle)), order,
            store=cycle.settlement, attempt_id=cycle.risk.grant.attempt_id,
            source_run_id=cycle.risk.session.intent_id, clock=r.now,
            submit=submit,
        )
        # SettlementStore uses IB's numeric ID. The account journal needs
        # the client scope too, since IB can reuse the number across clients.
        if report.broker_order_id:
            report = replace(report, broker_order_id=f"{r.ib.client.clientId}:{report.broker_order_id}")
        return report
    except SessionGuardRejected as exc:
        if cycle.submitted != before:
            # Dispatch treats this exception type as proof of non-submission.
            raise RuntimeError(_REVIEW) from exc
        raise
