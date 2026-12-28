"""Read a stable, order-free account book for registration or day recovery."""

from __future__ import annotations

from collections.abc import Callable

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pandas_market_calendars as mcal
from quant_platform_kit.common.pilot_reservations import PilotRiskFacts
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardRejected
from quant_platform_kit.risk.pilot_execution_limits import evaluate_pilot_losses

from .ibkr_flex_ledger import build_flex_ledger
from .ibkr_flex_source import FlexReport
from .v2_pilot_baseline import require
from .v2_pilot_config import PilotRuntimeConfig
from .v2_pilot_coverage import TradeConfirmation, execution_coverage
from .v2_pilot_facts import (
    PilotBaseline, _ET, _LOSS_TAGS, _build_risk, _flows, _holdings_capital, _read_account,
    allowed_capabilities,
)
from .v2_pilot_flex import require_final_activity
from .v2_pilot_market import PilotMarketDecision, read_pilot_market
from .v2_pilot_runtime import PilotRuntime


@dataclass(frozen=True, repr=False)
class Measurement:
    now: datetime
    sessions: dict[date, tuple[datetime, datetime]]
    coverage_start: datetime
    confirmations: tuple[TradeConfirmation, ...]
    through: date
    market: PilotMarketDecision
    report: FlexReport
    ledger: dict[str, Any]
    positions: dict[str, tuple[Decimal, Decimal]]
    executions: dict[str, Any]
    values: dict[str, Decimal]
    windows: tuple = ()
    confirmed: Decimal | None = None

    @property
    def shares(self) -> dict[str, int]:
        return {s: int(row[0]) for s, row in self.positions.items()}

    def facts(self, config: PilotRuntimeConfig, b: PilotBaseline) -> PilotRiskFacts:
        require(self.shares == b.positions and self.values["TotalCashValue"] == b.cash_usd)
        require(b.flex_through == self.through and b.trade_date == self.now.astimezone(_ET).date())
        day, total, clean = _flows(self.report, b)
        require(clean and day == 0 and total == b.flow)
        shares = {s: n for s, n in self.shares.items() if s in config.limits.allowed_symbols} if b.ledger else self.shares
        holdings, capital = _holdings_capital(shares, self.positions, self.market.quotes)
        facts = _build_risk(config, b, self.now, self.market.quotes, self.values, (True, True, True),
                            (day, total), ((), (), holdings, capital, Decimal(0), holdings))
        if b.pilot_start == b.trade_date:
            require(not evaluate_pilot_losses(facts=facts.loss, limits=config.limits, now=self.now).reasons)
        else:
            pnl = facts.loss.realized_pnl_since_start + facts.loss.unrealized_pnl_since_start
            require(abs(facts.loss.nav_usd - config.limits.initial_nav_usd - total - pnl) <= config.limits.pnl_tolerance_usd)
        return facts


def _sessions(first: date, through: date, day: date) -> dict[date, tuple[datetime, datetime]]:
    schedule = mcal.get_calendar("NYSE").schedule(first, day)
    windows = {
        opened.astimezone(_ET).date(): (opened, closed)
        for opened, closed in zip(schedule["market_open"].dt.to_pydatetime(),
                                  schedule["market_close"].dt.to_pydatetime(), strict=True)
    }
    require(first in windows and list(windows)[-2:] == [through, day])
    return windows


def activity_window(report: FlexReport, config: PilotRuntimeConfig, day: date, old: PilotBaseline | None):
    require_final_activity(report)
    ledger = build_flex_ledger(report, expected_account_ids=[config.account_id])
    require(ledger["currency"] == "USD" and ledger["account_capabilities"] in allowed_capabilities(config.account_id))
    through = date.fromisoformat(ledger["period"]["to"])
    require(through < day and (config.limits.books or date.fromisoformat(ledger["period"]["from"]) <= (old.trade_date if old else through)))
    sessions = _sessions(old.trade_date if old else through, through, day)
    return ledger, through, sessions


def _windows(r, old, ledger, sessions):
    if not old or not old.ledger:
        return ()
    start = old.flex_through + timedelta(days=1)
    available = date.fromisoformat(ledger["period"]["from"])
    through = date.fromisoformat(ledger["period"]["to"])
    windows = []
    # End each additional page on a trading close so the page has an
    # independent cash and positions checkpoint, including intervening weekends.
    while start < available:
        end = max(d for d in sessions if start <= d <= min(through, start + timedelta(days=30)))
        report = r.read_flex(start.isoformat(), end.isoformat())
        require_final_activity(report)
        page = build_flex_ledger(report, expected_account_ids=[old.account_id])
        require(page["currency"] == "USD" and page["account_capabilities"] in allowed_capabilities(old.account_id))
        require(page["period"]["from"] == start.isoformat() and page["period"]["to"] == end.isoformat())
        windows.append((end, report, page))
        start = end + timedelta(days=1)
    return tuple(windows)


def stable_book(book, values: dict[str, Decimal], stable: bool):
    positions, orders, executions = book
    require(stable and not orders and all(values[tag].is_finite() for tag in _LOSS_TAGS))
    return positions, executions


def measure(
    r: PilotRuntime, config: PilotRuntimeConfig, day: date, old: PilotBaseline | None,
    before_sample: Callable[[], None] | None = None,
) -> Measurement:
    report = r.read_flex()
    ledger, through, sessions = activity_window(report, config, day, old)
    windows = _windows(r, old, ledger, sessions)
    cutoff = sessions[through][1]
    gateway, confirmations = execution_coverage(r, cutoff, r.now())
    keys = dict(r.read_order_keys()) if old else {}
    with r.open_quotes(config.limits) as read_quote:
        market = read_pilot_market(r.ib, limits=config.limits, read_quote=read_quote, utc_now=r.now, monotonic=r.monotonic)
    opened = market.market_open
    if market.reason or opened is None or opened.astimezone(_ET).date() != day:
        raise ValueError("PILOT_MARKET_UNAVAILABLE")
    require(opened == sessions[day][0])
    now = r.now()

    def start_sample():
        assert market.sample_check is not None
        if reason := market.sample_check(r.now()):
            raise SessionGuardRejected(reason)
        assert before_sample is not None
        return before_sample()

    book, values, stable = _read_account(
        r.ib, config, old, now, market.quotes, keys, cutoff, include_overnight=True,
        before_sample=start_sample if before_sample is not None else None,
    )
    positions, executions = stable_book(book, values, stable)
    requested = min(cutoff, old.observed_at) if old else cutoff
    start = max(requested.replace(microsecond=0), gateway)
    require(all(row[3] < cutoff for row in executions.values()))
    require(market.recheck is not None and market.recheck(r.now()) is None)
    return Measurement(now, sessions, start, confirmations, through, market, report, ledger, positions, executions, values, windows)
