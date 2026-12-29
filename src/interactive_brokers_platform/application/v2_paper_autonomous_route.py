"""Server-owned inputs for one scheduled, isolated V2 paper cycle."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import date, timedelta
import logging
import math
import os
from time import monotonic, perf_counter
from zoneinfo import ZoneInfo

from flask import request
import pandas_market_calendars as mcal
from quant_platform_kit.common.observability_contracts import build_broker_heartbeat_observation
from quant_platform_kit.risk import advance_flow_adjusted_hwm, estimate_ibkr_commission_usd
from quant_platform_kit.risk.broker_heartbeat import evaluate_broker_heartbeat
from quant_platform_kit.risk.capital_scaling import advance_capital_scaling
from quant_platform_kit.risk.central_halt import evaluate_central_halt
import requests

from interactive_brokers_platform.application._execution_account_state import (
    SETTLED_CASH_MAX_AGE_SECONDS, SETTLED_CASH_REFRESH_TIMEOUT_SECONDS, _SettledCashDeadlineIB, _settled_cash_for_currency,
)
from interactive_brokers_platform.application.quote_sampler import fetch_quote_samples, sample_quotes
from interactive_brokers_platform.application.v2_autonomous_cycle import (
    AutonomousV2CycleConfig, AutonomousV2CycleResult, _hwm_state, _load_scaling_state,
    _planning_spec, _save_scaling_state, _stamp, run_autonomous_v2_cycle,
)
from interactive_brokers_platform.application.v2_paper_execute_route import (
    EXECUTE_FLAG_ENV, FROZEN_NAV_ENV, _PaperOrderDelegate, _bound_paper_account,
    _dry_run_flag, _execution_guard, _probe_heartbeat, _refused, _rejected,
    _strict_true, _utc_now, connect_paper_execution_client,
    inspect_paper_account_state, load_halt_marker,
)
from interactive_brokers_platform.application.v2_paper_route import (
    DEFAULT_MAX_HALF_SPREAD_BPS, DEFAULT_SERVICE_NAME, _json_response,
)
from interactive_brokers_platform.application.v2_paper_service import _nav_s_for_cycle
from interactive_brokers_platform.application.v2_paper_state_store import (
    GcsV2CycleClaimStore, GcsV2HwmStateStore, compute_intents_digest,
)

LOGGER = logging.getLogger(__name__)
_NY = ZoneInfo("America/New_York")
_SYMBOLS = ("GLD", "IEF", "QLD", "QQQ", "SCHD", "SHY", "SPY", "XLK")


def _sessions(moment):
    today = moment.astimezone(_NY).date()
    schedule = mcal.get_calendar("NYSE").schedule(today - timedelta(days=550), today)
    if schedule.empty or schedule.index[-1].date() != today:
        return []
    if not schedule.market_open.iloc[-1] <= moment < schedule.market_close.iloc[-1]:
        raise ValueError("outside_regular_session")
    return [stamp.date().isoformat() for stamp in schedule.index]


def _signal_inputs(sessions):
    # Today's open confirms whether the preceding close was a month end.
    signal = sessions[-2]
    ends = [a for a, b in zip(sessions[:-1], sessions[1:], strict=True) if a[:7] != b[:7]][-13:]
    if len(ends) != 13 or len(sessions) < 201:
        raise ValueError("incomplete_calendar")
    monthly = {}
    for symbol in _SYMBOLS:
        response = requests.get(
            f"https://api.tiingo.com/tiingo/daily/{symbol}/prices",
            params={"startDate": ends[0], "endDate": signal, "format": "json"},
            headers={"Authorization": "Token " + os.environ["TIINGO_API_KEY"]},
            timeout=15, allow_redirects=False,
        )
        if response.status_code != 200:
            raise ValueError("history_unavailable")
        prices = {}
        for row in response.json():
            day = date.fromisoformat(row["date"][:10]).isoformat()
            if day > signal:
                continue
            close = row["adjClose"]
            if type(close) not in (int, float) or not math.isfinite(close) or close <= 0 or day in prices:
                raise ValueError("invalid_history")
            prices[day] = close
        if signal not in prices:
            raise ValueError("stale_history")
        monthly[symbol] = [prices[b] / prices[a] - 1 for a, b in zip(ends[:-1], ends[1:], strict=True)]
        if symbol == "SPY":
            spy = [prices[day] for day in sessions[-201:-1]]
    return {"monthly_total_returns": monthly, "spy_daily_closes": spy}


def _account_usd(rows, account, tag):
    value, = [
        float(row.value) for row in rows
        if row.account == account and row.tag == tag and row.currency == "USD"
        and not getattr(row, "modelCode", "")
    ]
    if not math.isfinite(value) or value < 0:
        raise ValueError("invalid_account_value")
    return value


def _settled_cash(ib, account, sources=None):
    cash = _settled_cash_for_currency(ib, currency="USD", account_ids=(account,), sources=sources)
    if cash is None or cash < 0:
        raise ValueError("settled_cash_unverified")
    return cash


def _position_totals(positions, account):
    refreshed = {}
    for item in positions:
        if (item.account != account or item.contract.secType != "STK" or item.contract.symbol not in _SYMBOLS
                or item.position < 0 or not float(item.position).is_integer() or getattr(item, "stale", False)):
            raise ValueError("unsupported_position")
        for field in ("observed_at", "as_of"):
            observed = getattr(item, field, None)
            if observed is not None and not 0 <= (_utc_now() - observed).total_seconds() <= SETTLED_CASH_MAX_AGE_SECONDS:
                raise ValueError("stale_position")
        if item.position:
            symbol = item.contract.symbol
            refreshed[symbol] = refreshed.get(symbol, 0) + int(item.position)
    return refreshed


def _broker_state(ib, account):
    rows = ib.accountSummary(account)
    timeout, errors = getattr(ib, "RequestTimeout", 0), getattr(ib, "RaiseRequestErrors", False)
    bound = SETTLED_CASH_REFRESH_TIMEOUT_SECONDS
    try:
        ib.RequestTimeout = min(timeout, bound) if timeout and timeout > 0 else bound
        ib.RaiseRequestErrors = True
        ib.reqAllOpenOrders()
        started = monotonic()
        positions = ib.reqPositions()  # Blocks through positionEnd, unlike positions().
    finally:
        ib.RequestTimeout, ib.RaiseRequestErrors = timeout, errors
    if monotonic() - started > bound:
        raise TimeoutError("position_refresh_timeout")
    refreshed = _position_totals(positions, account)
    snapshot, working = inspect_paper_account_state(ib, account, _utc_now)
    if refreshed != snapshot.positions:
        raise ValueError("positions_out_of_sync")
    return {
        "ending_equity_usd": _account_usd(rows, account, "NetLiquidation"),
        "settled_cash_usd": _settled_cash(ib, account),
        "current_shares": refreshed,
        "position_snapshot": snapshot, "has_working_orders": working,
    }


class _AcknowledgedIB:
    """Pump the SDK until the broker accepts the order. Fills can come later."""

    def __init__(self, ib):
        self.ib = ib

    def __getattr__(self, name):
        return getattr(self.ib, name)

    def placeOrder(self, contract, order):
        trade = self.ib.placeOrder(contract, order)
        deadline = monotonic() + 10
        while trade.orderStatus.status in ("PendingSubmit", "ApiPending", "ApiPendingSubmit"):
            remaining = deadline - monotonic()
            if remaining <= 0 or not self.ib.waitOnUpdate(timeout=remaining):
                raise TimeoutError("broker_ack_timeout")
        if trade.orderStatus.status not in ("Submitted", "PreSubmitted", "PartiallyFilled", "Filled"):
            raise RuntimeError("broker_ack_failed")
        return trade


class _AutonomousOrders:
    def __init__(self, ib, config, cash):
        self.ib = ib
        self.account = config.account_id
        self.pricing = config.to_service_config().commission_schedule
        self.remaining = cash

    def submit_order(self, order):
        client = _AcknowledgedIB(self.ib)
        if order.side == "sell":
            return _PaperOrderDelegate(client, self.account, wait_seconds=0).submit_order(order)
        started = monotonic()
        sources = set()
        cash = min(self.remaining, _settled_cash(self.ib, self.account, sources))
        fee = estimate_ibkr_commission_usd(int(order.quantity), order.limit_price, pricing_plan=self.pricing)
        with _SettledCashDeadlineIB(
            client, refresh_started=started, account_id=self.account, currency="USD",
            dated="SettledCashByDate" in sources,
            buying_power=cash - fee, reserved=fee, quantity_step=1, minimum_order_notional=0,
        ) as guarded:
            # The immutable claim covers this exact intent. Never silently resize it.
            guarded.prepare_claimed_intent(order, exchange="SMART", currency="USD")
            report = _PaperOrderDelegate(guarded, self.account, wait_seconds=0).submit_order(order)
            self.remaining = guarded.remaining_buying_power - order.quantity * order.limit_price
            return report


def _observation(source, latency):
    return build_broker_heartbeat_observation(source, "ok", _utc_now(), latency)


def vps_probe_heartbeat(started: float) -> dict[str, object]:
    """Measure QPK's TCP preflight and Gateway login once per connection."""
    return _observation("vps_probe", (perf_counter() - started) * 1000)


def observe_broker_heartbeats(ib, vps, data):
    """The three observations the heartbeat gate needs, probed at call time."""
    return (vps, data, _probe_heartbeat(ib, 0, _utc_now()))


def _daily_risk(state, scaling, equity, tier, signal, stamp):
    """Advance HWM and the drawdown ratchet without evaluating a new signal."""
    spec = _planning_spec(tier)
    cfg = spec.capital_scaling_config(tier)
    nav, reasons = _nav_s_for_cycle(
        spec=spec, prior_net_deposits_usd=state.cumulative_net_deposits_usd, flows=(), session_ledger_navs=None,
    )
    update = advance_flow_adjusted_hwm(_hwm_state(state), ending_equity_usd=equity, tier_loss_budget_d=cfg.dd_budget)
    if reasons or not update.ok or nav is None or spec.lambda_curve is None:
        raise ValueError("invalid_daily_risk")
    nxt = update.next_state
    decision = advance_capital_scaling(
        scaling, config=cfg, curve=spec.lambda_curve, nav_s=nav, twr_index=nxt.twr_index,
        # QPK requires a seed for the first risk checkpoint, even on a no-order day.
        rebalance=scaling is None, initial_peak_index=nxt.twr_peak_index, initial_peak_nav_s=nav,
    )
    return replace(state, **asdict(nxt), last_signal_date=signal, updated_at=stamp), decision.state


def _zero_order_day(config, states, claims, broker):
    signal = config.signal_date

    def result(status, ok, reason=None):
        return AutonomousV2CycleResult(
            status, ok, 0, signal, config.risk_tier, config.dry_run_only, reason_code=reason,
            state_persisted=status == "completed", claim_completed=status == "completed",
        )

    if broker["has_working_orders"]:
        return result("blocked", False, "working_orders_present")
    state, generation = states.load_or_bootstrap(
        frozen_nav_usd=config.frozen_paper_nav_usd, allow_bootstrap=config.allow_bootstrap,
    )
    scaling, scale_gen = _load_scaling_state(states, state, None, None, require_durable=True)
    stamp = _stamp(_utc_now)
    updated, scaled = _daily_risk(state, scaling, broker["ending_equity_usd"], config.risk_tier, signal, stamp)
    if config.dry_run_only:
        return result("dry_run_ok", True)
    acquired = claims.acquire_claim(signal, intent_digest=compute_intents_digest([]), planned_orders_count=0, now=_utc_now)
    if acquired.outcome != "acquired":
        return result(acquired.outcome, acquired.outcome == "already_completed")
    _save_scaling_state(states, scaled, gen=scale_gen, signal_date=signal, updated_at=stamp, scaling_store=None)
    states.save_optimistic(updated, if_generation_match=generation)
    claims.mark_completed(acquired.claim, generation=acquired.generation, orders_placed=0, now=_utc_now)
    return result("completed", True)


def _cycle(main, config, sessions, states, claims):
    if evaluate_central_halt(load_halt_marker(), now=_utc_now()).halted:
        return _refused("central_halt")
    # V2 target architecture, Bucket A and shadow lane §4.1: month-end close, t+1 open.
    rebalance = sessions[-2][:7] != sessions[-1][:7]
    market = _signal_inputs(sessions) if rebalance else {}
    host = main.get_ib_host()
    started = perf_counter()
    with connect_paper_execution_client(
        host=host, port=main.IB_PORT, client_id=main.IB_CLIENT_ID,
        timeout=main.IB_CONNECT_TIMEOUT_SECONDS,
    ) as ib:
        vps = vps_probe_heartbeat(started)
        if list(ib.managedAccounts()) != [config.account_id]:
            return _refused("gateway_account_mismatch")
        samples = fetch_quote_samples(ib, _SYMBOLS, realtime_only=True)
        rows = sample_quotes(_SYMBOLS, quote_source=lambda _: samples, now=_utc_now())["quotes"]
        if any(r["status"] != "ok" or r.get("market_data_type") != 1
               or r["spread_bps"] > 2 * DEFAULT_MAX_HALF_SPREAD_BPS for r in rows):
            return _refused("invalid_quote")
        market["quotes"] = {r["symbol"]: r for r in rows}
        market["prices_usd"] = {r["symbol"]: (r["bid"] + r["ask"]) / 2 for r in rows}
        data = _observation("market_data", max(r["latency_ms"] for r in rows))
        if not callable(getattr(ib, "reqCurrentTime", None)):
            return _refused("gateway_probe_unavailable")
        broker = _broker_state(ib, config.account_id)

        def heartbeat():
            return observe_broker_heartbeats(ib, vps, data)

        # Zero-intent plans never reach the per-order guard.
        if not evaluate_broker_heartbeat(
            heartbeat(), required_sources=config.to_service_config().required_heartbeat_sources, now=_utc_now(),
        ).healthy:
            return _refused("broker_heartbeat_failed")
        if not rebalance:
            result = _zero_order_day(config, states, claims, broker)
        else:
            result = run_autonomous_v2_cycle(
                config, state_store=states, claim_store=claims,
                market_data_loader=lambda: market, broker_state_loader=lambda: broker,
                broker_recovery_inspector=lambda: {
                    "broker_open_orders": [{} for _ in ib.openTrades()],
                    "broker_executions": [{} for _ in ib.fills()],
                    "broker_positions": broker["current_shares"], "settled_cash_usd": broker["settled_cash_usd"],
                },
                halt_marker_loader=load_halt_marker,
                heartbeat_loader=heartbeat,
                delegate=_AutonomousOrders(ib, config, broker["settled_cash_usd"]), now=_utc_now,
            )
    print(f"v2_paper signal={config.signal_date} status={result.status} orders={result.orders_placed} "
          f"reason={result.reason_code}", flush=True)
    return _json_response({**result.as_dict(), "live_enabled": False}, 200 if result.ok else 422)


def _prior_resolved(states, claims, config, sessions):
    state, generation = states.load_or_bootstrap(
        frozen_nav_usd=config.frozen_paper_nav_usd, allow_bootstrap=config.allow_bootstrap,
    )
    if not generation:
        if not config.allow_bootstrap or claims.has_prior_claim(config.signal_date):
            return False
    elif state.last_signal_date == config.signal_date:
        # A replay must find the same claim, even after a partial checkpoint.
        claims.load_claim(config.signal_date)
    else:
        prior, _ = claims.load_claim(sessions[-3])
        if state.last_signal_date != sessions[-3] or prior.status not in ("completed", "resolved_by_owner"):
            return False
    return True


def handle_v2_paper_autonomous(main):
    if not _strict_true("IBKR_V2_PAPER_AUTONOMOUS_ENABLED"):
        return _refused("v2_paper_autonomous_disabled")
    reason = _execution_guard(main)
    if reason:
        return _refused(reason)
    account = _bound_paper_account(main)
    if account is None:
        return _refused("paper_account_binding_required")
    dry_run, reason = _dry_run_flag()
    if dry_run is None or _strict_true(EXECUTE_FLAG_ENV):
        return _refused(reason or "manual_execute_must_be_disabled")
    if request.get_json(silent=True) != {} or request.args:
        return _rejected("empty_object_required")
    try:
        moment = _utc_now()
        start = date.fromisoformat(os.environ["IBKR_V2_PAPER_START"])
        end = date.fromisoformat(os.environ["IBKR_V2_PAPER_END"])
        if not start <= moment.astimezone(_NY).date() <= end:
            return _refused("outside_paper_period")
        sessions = _sessions(moment)
        if not sessions:
            return _json_response({"status": "no_session", "orders_placed": 0}, 200)
        first = sessions[-1] == start.isoformat()
        config = AutonomousV2CycleConfig(
            service_name=os.environ.get("IBKR_V2_PAPER_SERVICE_NAME", DEFAULT_SERVICE_NAME),
            account_id=account, signal_date=sessions[-2], order_type="limit",
            frozen_paper_nav_usd=float(os.environ[FROZEN_NAV_ENV]), dry_run_only=dry_run,
            allow_bootstrap=first and _strict_true("IBKR_V2_PAPER_ALLOW_BOOTSTRAP"),
        )
        states = GcsV2HwmStateStore(os.environ["IBKR_V2_PAPER_STATE_GCS_URI"])
        claims = GcsV2CycleClaimStore(os.environ["IBKR_V2_PAPER_CLAIM_GCS_PREFIX"])
        if not _prior_resolved(states, claims, config, sessions):
            return _refused("previous_cycle_unresolved")
        return _cycle(main, config, sessions, states, claims)
    except Exception as exc:
        LOGGER.error("v2_paper_autonomous_failed error_type=%s", type(exc).__name__)
        return _json_response({"status": "error", "reason": "v2_paper_autonomous_failed"}, 503)
