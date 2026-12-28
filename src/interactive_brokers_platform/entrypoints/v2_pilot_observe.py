"""One diagnostic PAPER cycle. Only the HTTP adapter can publish its report."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any

from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError

from ..application.v2_pilot_baseline import BaselineState, require
from ..application.v2_pilot_config import DELAYED
from ..application.v2_pilot_coverage import TradeConfirmation, check_coverage
from ..application.v2_pilot_facts import OrderKeys, _ET
from ..application.v2_pilot_flex import FlexEvidenceError
from ..application.v2_pilot_measurement import Measurement, activity_window, stable_book
from ..application.v2_pilot_observe import ObserveRuntime, preview_plan, preview_roll
from ..application.v2_pilot_quotes import QuoteEvidence
from ..application.v2_pilot_signal_state import SignalError
from ..application.ibkr_flex_source import FlexReport


def blocked_report(reasons: list[str], runtime: ObserveRuntime | None = None) -> dict[str, Any]:
    report: dict[str, Any] = dict(
        status="blocked", reasons=reasons, roll=None, plan=None,
        book=dict(
            working_orders=None, working_orders_reason="NOT_READ",
            pilot_working_orders=None, pilot_working_orders_reason="NOT_READ",
            pending_reservations=None, pending_reservations_reason="NOT_READ",
        ),
    )
    if runtime and runtime.config.limits.allowed_quote_sources == {DELAYED}:
        report["quotes"] = QuoteEvidence(delayed=True).report({})
    return report


def _working_counts(counts: dict[str, Any], orders: dict, keys: OrderKeys | None) -> None:
    # A stable book with working orders still blocks the roll preview.
    counts.update(working_orders=len(orders), working_orders_reason=None)
    if keys is not None:
        matched = len(orders.keys() & set(keys.values()))
        counts.update(pilot_working_orders=matched, pilot_working_orders_reason=None)


def _read_keys(r: ObserveRuntime, counts: dict[str, Any], reason: str) -> OrderKeys:
    counts["pilot_working_orders_reason"] = reason
    keys = r.read_order_keys()
    counts["pilot_working_orders_reason"] = "NOT_READ"
    return keys


def _read_book(r: ObserveRuntime, counts: dict[str, Any], keys: OrderKeys | None, args: tuple) -> tuple:
    counts["working_orders_reason"] = "BROKER_BOOK_UNAVAILABLE"
    if keys is not None:
        counts["pilot_working_orders_reason"] = "BROKER_BOOK_UNAVAILABLE"
    book, values, stable = r.read_account(*args)
    if stable:
        _working_counts(counts, book[1], keys)
    return book, values, stable


@dataclass(frozen=True)
class _Coverage:
    report: FlexReport
    ledger: dict[str, Any]
    through: date
    sessions: dict[date, tuple[datetime, datetime]]
    gateway_start: datetime
    confirmations: tuple[TradeConfirmation, ...]


def _coverage(
    r: ObserveRuntime, saved: BaselineState | None, day: date, result: dict[str, Any],
) -> _Coverage | None:
    evidence = result["coverage"]["flex_gap"]
    reason = "ACTIVITY_UNAVAILABLE"
    try:
        report = r.read_flex()
        reason = "ACTIVITY_WINDOW_INVALID"
        old = saved.baseline if saved and saved.baseline.trade_date < day else None
        ledger, through, sessions = activity_window(report, r.config, day, old)
        evidence["activity_final"] = True
        cutoff = sessions[through][1]
        midnight = datetime.combine(day, time.min, _ET)
        evidence.update(through=through.isoformat(), cutoff=cutoff.isoformat())
        result["coverage"]["gateway"]["start"] = midnight.isoformat()
        reason = "TRADE_CONFIRMATION_UNAVAILABLE"
        gap = r.read_trade_confirmations(cutoff, midnight)
        evidence.update(start=gap.coverage_start.isoformat(), end=gap.coverage_end.isoformat(), rows=len(gap.rows))
        reason = "TRADE_CONFIRMATION_GAP"
        if any(row.execution_time >= cutoff for row in gap.rows):
            reason = "EXECUTION_SINCE_CUTOFF"
        rows = check_coverage(r.config.account_id, gap, cutoff, midnight)
        evidence.update(passed=True, reason=None)
        return _Coverage(report, ledger, through, sessions, midnight, rows)
    except FlexEvidenceError as exc:
        reason = exc.reason
    except Exception:
        # Provider text can include account numbers, query identifiers or credentials.
        pass
    evidence["reason"] = reason
    result["reasons"].append(reason)
    return None


def _measure(
    r: ObserveRuntime, saved: BaselineState | None, coverage: _Coverage | None,
    day: date, result: dict[str, Any],
) -> Measurement | None:
    evidence = QuoteEvidence(delayed=r.config.limits.allowed_quote_sources == {DELAYED})
    sampled = {}
    gateway = result["coverage"]["gateway"]
    counts = result["book"]
    reason = "PILOT_ORDER_KEYS_UNAVAILABLE"
    try:
        old = saved.baseline if saved else None
        keys = _read_keys(r, counts, reason) if old and coverage else None
        reason = "PILOT_QUOTE_UNAVAILABLE"
        with r.open_market(evidence) as market:
            sampled = market.quotes
            if market.reason:
                raise PilotLimitError(market.reason)
            if coverage is None:
                return None
            reason = "PILOT_FACTS_INCOMPLETE"
            require(market.market_open == coverage.sessions[day][0])
            cutoff = coverage.sessions[coverage.through][1]
            now = r.now()
            gateway.update(reason=reason, end=now.isoformat())
            book, values, stable = _read_book(r, counts, keys, (old, now, market, keys or {}, cutoff))
            positions, executions = stable_book(book, values, stable)
            if any(row[3] >= cutoff for row in executions.values()):
                gateway["reason"] = "EXECUTION_SINCE_CUTOFF"
                raise PilotLimitError("EXECUTION_SINCE_CUTOFF")
            gateway.update(passed=True, reason=None)
            requested = min(cutoff, old.observed_at) if old else cutoff
            start = max(requested.replace(microsecond=0), coverage.gateway_start)
            if market.recheck is None:
                raise PilotLimitError("PILOT_CLOCK_INVALID")
            if error := market.recheck(r.now()):
                raise PilotLimitError(error)
            if not evidence.healthy():
                raise PilotLimitError("PILOT_QUOTE_UNAVAILABLE")
            return Measurement(now, coverage.sessions, start, coverage.confirmations, coverage.through,
                               market, coverage.report, coverage.ledger, positions, executions, values)
    except PilotLimitError as exc:
        reason = exc.code
    except Exception:
        pass
    finally:
        result["quotes"] = evidence.report(sampled)
    result["reasons"].append(reason)
    return None


def run_pilot_observe(runtime: ObserveRuntime) -> dict[str, Any]:
    if not isinstance(runtime, ObserveRuntime):
        raise TypeError("readonly_paper_required")
    now = runtime.now()
    day = now.astimezone(_ET).date()
    report = blocked_report([])
    report.update(
        target_id=runtime.config.limits.target_id, observed_at=now.isoformat(),
        coverage=dict(flex_gap=dict(passed=False), gateway=dict(passed=False, reason="NOT_CHECKED")),
    )
    try:
        saved = runtime.read_baseline()
        if saved is None:
            report["reasons"].append("PILOT_BASELINE_MISSING")
    except Exception:
        saved = None
        report["reasons"].append("PILOT_BASELINE_INVALID")
    coverage = _coverage(runtime, saved, day, report)
    measurement = _measure(runtime, saved, coverage, day, report)
    if measurement is None or saved is None:
        return report
    reason = "PILOT_ROLL_PREVIEW_FAILED"
    try:
        candidates, snapshot, signal = preview_roll(runtime, saved, measurement, report["book"])
        report["roll"] = dict(
            from_date=saved.baseline.trade_date.isoformat(),
            sessions=[dict(trade_date=b.trade_date.isoformat(), flex_through=b.flex_through.isoformat(),
                           day_start_nav_usd=str(b.day_start_nav_usd)) for b in candidates],
        )
        reason = "PILOT_PLAN_UNAVAILABLE"
        plan = preview_plan(runtime.config, snapshot, signal, trend_off=runtime.trend_off)
        report["plan"] = plan
        report["reasons"].extend(plan["reasons"])
        if plan["valid"] and not report["reasons"]:
            report["status"] = "observed"
    except SignalError as exc:
        report["reasons"].extend(exc.reasons)
    except PilotLimitError as exc:
        report["reasons"].append(exc.code)
    except Exception:
        report["reasons"].append(reason)
    return report
