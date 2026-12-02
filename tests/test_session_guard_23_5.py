"""Offline session-guard coverage for the US 23/5 transition on 2026-12-06.

The runtime gate is ``entrypoints.cloud_run.is_market_open_now``.  It uses the
configured exchange calendar's regular session, so these tests freeze the clock
instead of relying on the wall clock or a network call.

The route tests use the production calendar helper (never a lambda stand-in)
and replace every outbound side effect with an in-memory double: report
persistence returns a synthetic, already-confirmed ``gs://`` URI; notification
senders record instead of sending; and the fake strategy never reaches a
production order adapter.
"""

from __future__ import annotations

import sys
from datetime import datetime
from types import SimpleNamespace

import pandas_market_calendars as market_calendars
import pytest
import pytz

from interactive_brokers_platform.application import ibkr_order_execution
from interactive_brokers_platform.application.account_new_risk_gate_support import set_cycle_snapshot
from interactive_brokers_platform.entrypoints import cloud_run
from quant_platform_kit.common.models import OrderIntent
from quant_platform_kit.execution import SessionGuardedExecutionPort, SessionGuardRejected
from quant_platform_kit.risk.account_new_risk_gate import InjectedReconciliationSnapshot

MARKET_TIMEZONE = pytz.timezone("America/New_York")
SYNTHETIC_REPORT_URI = "gs://example-synthetic/reports/run.json"


@pytest.fixture(autouse=True)
def _healthy_new_risk_snapshot():
    """Keep the unrelated account new-risk gate permissive so submit is reached."""
    set_cycle_snapshot(
        InjectedReconciliationSnapshot(
            observation_status="COMPLETE",
            reconciliation_status="VERIFIED",
            circuit_breaker_state="CLOSED",
            equity_usd=100_000.0,
            peak_equity_usd=100_000.0,
        )
    )
    yield
    set_cycle_snapshot(None)


class _FrozenClock:
    """A movable America/New_York clock shared by guard and strategy doubles."""

    def __init__(self, moment):
        self.moment = moment

    @classmethod
    def at(cls, year: int, month: int, day: int, hour: int, minute: int, second: int = 0):
        return cls(MARKET_TIMEZONE.localize(datetime(year, month, day, hour, minute, second)))

    def advance_to(self, hour: int, minute: int, second: int = 0) -> None:
        self.moment = self.moment.replace(hour=hour, minute=minute, second=second)

    def now(self, tz=None):
        return self.moment.astimezone(tz) if tz is not None else self.moment.replace(tzinfo=None)


def _freeze_clock(monkeypatch, clock: _FrozenClock) -> None:
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now(tz)

    monkeypatch.setattr(cloud_run, "datetime", FrozenDatetime)


def _freeze_session_guard_clock(monkeypatch, clock: _FrozenClock) -> None:
    """Freeze the QPK submit-time guard to the shared movable clock."""
    from quant_platform_kit.common import session_guarded_execution_port as guard

    class FrozenGuardDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            target = tz or clock.moment.tzinfo
            localized = clock.moment.astimezone(target)
            return cls(
                localized.year,
                localized.month,
                localized.day,
                localized.hour,
                localized.minute,
                localized.second,
                localized.microsecond,
                tzinfo=target,
            )

    monkeypatch.setattr(guard, "datetime", FrozenGuardDatetime)


def _restore_production_calendar(monkeypatch) -> None:
    """Undo the shared ``strategy_module`` fixture's fail-closed calendar stub."""
    monkeypatch.setitem(sys.modules, "pandas_market_calendars", market_calendars)


class _BrokerDouble:
    """Count real broker submits; the guard must reject before any call."""

    def __init__(self):
        self.placed = []

    def qualifyContracts(self, contract):
        return [contract]

    def placeOrder(self, contract, order):
        self.placed.append((contract, order))
        return SimpleNamespace(
            order=SimpleNamespace(orderId=len(self.placed)),
            orderStatus=SimpleNamespace(status="Submitted", filled=0.0, avgFillPrice=0.0),
        )


class _AdvancingBrokerDouble(_BrokerDouble):
    """Advance the shared clock while contract qualification is blocking."""

    def __init__(self, clock, *, hour, minute, second=0):
        super().__init__()
        self.clock = clock
        self.target = (hour, minute, second)
        self.qualified = 0

    def qualifyContracts(self, contract):
        self.qualified += 1
        self.clock.advance_to(*self.target)
        return [contract]


def _market_order_intent(symbol="SPY", quantity=1, *, account_id=None):
    return OrderIntent(
        symbol=symbol,
        side="buy",
        quantity=quantity,
        order_type="market",
        account_id=account_id,
    )


def _submit_market_order(broker, order_intent=None):
    return ibkr_order_execution.submit_order_intent(
        broker,
        order_intent or _market_order_intent(),
        wait_seconds=0,
        stock_factory=lambda symbol, exchange, currency: SimpleNamespace(
            symbol=symbol, exchange=exchange, currency=currency
        ),
        market_order_factory=lambda side, quantity: SimpleNamespace(
            action=side, totalQuantity=quantity, tif=""
        ),
    )


def _is_open_at(monkeypatch, year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> bool:
    _freeze_clock(monkeypatch, _FrozenClock.at(year, month, day, hour, minute, second))
    return cloud_run.is_market_open_now()


@pytest.mark.parametrize(
    "hour,minute,second,expected",
    [
        (9, 29, 59, False),
        (9, 30, 0, True),
        (15, 59, 59, True),
        (16, 0, 0, False),
        (8, 0, 0, False),
        (17, 0, 0, False),
        (20, 30, 0, False),
        (3, 0, 0, False),
    ],
)
def test_regular_session_accepts_only_0930_to_1600_new_york(monkeypatch, hour, minute, second, expected):
    assert _is_open_at(monkeypatch, 2026, 12, 7, hour, minute, second) is expected


@pytest.mark.parametrize("month,day", [(11, 27), (12, 24)])
@pytest.mark.parametrize(
    "hour,minute,second,expected",
    [
        (9, 29, 59, False),
        (9, 30, 0, True),
        (12, 59, 59, True),
        (13, 0, 0, False),
        (13, 0, 1, False),
        (15, 59, 59, False),
    ],
)
def test_half_day_sessions_stop_at_1300_new_york(monkeypatch, month, day, hour, minute, second, expected):
    # 2026-11-27 is the day after Thanksgiving; 2026-12-24 is Christmas Eve.
    assert _is_open_at(monkeypatch, 2026, month, day, hour, minute, second) is expected


@pytest.mark.parametrize(
    "year,month,day",
    [
        (2026, 11, 26),  # Thanksgiving
        (2026, 12, 25),  # Christmas
        (2026, 12, 5),   # Saturday
        (2026, 12, 6),   # Sunday, the advertised 23/5 start date
    ],
)
def test_holidays_and_weekends_are_closed(monkeypatch, year, month, day):
    assert _is_open_at(monkeypatch, year, month, day, 12, 0) is False


@pytest.mark.parametrize(
    "year,month,day",
    [
        (2026, 10, 30),  # Friday before US DST ends on 2026-11-01 (EDT)
        (2026, 11, 2),   # Monday after US DST ends (EST)
        (2027, 3, 12),   # Friday before US DST starts on 2027-03-14 (EST)
        (2027, 3, 15),   # Monday after US DST starts (EDT)
    ],
)
@pytest.mark.parametrize(
    "hour,minute,second,expected",
    [
        (9, 29, 59, False),
        (9, 30, 0, True),
        (15, 59, 59, True),
        (16, 0, 0, False),
    ],
)
def test_regular_session_boundaries_hold_across_2026_and_2027_dst_changes(
    monkeypatch, year, month, day, hour, minute, second, expected
):
    assert _is_open_at(monkeypatch, year, month, day, hour, minute, second) is expected


@pytest.mark.parametrize(
    "year,month,day,hour,minute",
    [
        (2026, 12, 6, 20, 30),   # Sunday-evening 23/5 start is not the regular session
        (2026, 12, 7, 3, 0),     # overnight session after the 2026-12-06 transition
        (2026, 12, 7, 20, 30),   # overnight session on a 23/5 weekday
        (2026, 12, 8, 3, 0),     # overnight session after midnight
    ],
)
def test_overnight_23_5_times_are_refused(monkeypatch, year, month, day, hour, minute):
    assert _is_open_at(monkeypatch, year, month, day, hour, minute) is False


def test_calendar_factory_failure_fails_closed(monkeypatch):
    _freeze_clock(monkeypatch, _FrozenClock.at(2026, 12, 7, 12, 0))
    _restore_production_calendar(monkeypatch)
    messages = []

    assert cloud_run.is_market_open_now(
        calendar_name="NOT-A-REGISTERED-CALENDAR", logger=messages.append
    ) is False
    assert messages and "failing closed" in messages[0]


def _route_module(strategy_module_factory, monkeypatch, **env_overrides):
    """Load the route with explicit session env, then restore the real calendar."""
    env = {
        "IBKR_FORCE_RUN": "false",
        "QSL_IBKR_FORCE_RUN": "false",
        "IBKR_MARKET_CALENDAR": "NYSE",
        "IBKR_MARKET_TIMEZONE": "America/New_York",
        "IBKR_ORDER_SETTLEMENT_ENABLED": "false",
    }
    env.update(env_overrides)
    module = strategy_module_factory(**env)
    _restore_production_calendar(monkeypatch)
    return module


def _stub_route_side_effects(module, monkeypatch, reports, notifications) -> None:
    """Keep the route fully offline: in-memory report, no notification transport."""

    def persist(report, **_kwargs):
        reports.append(dict(report))
        return SYNTHETIC_REPORT_URI

    monkeypatch.setattr(module, "persist_execution_report", persist)
    monkeypatch.setattr(module, "send_tg_message", lambda message: notifications.append(("telegram", message)) or True)
    monkeypatch.setattr(
        module,
        "publish_notification",
        lambda **kwargs: notifications.append(("notification", kwargs)) or True,
    )
    monkeypatch.setattr(
        module,
        "_publish_runtime_failure_notification",
        lambda **kwargs: notifications.append(("failure", kwargs)) or True,
    )
    monkeypatch.setattr(module, "_notify_runtime_error", lambda *args, **kwargs: False)
    monkeypatch.setattr(module, "publish_strategy_plugin_alerts", lambda *args, **kwargs: None)
    monkeypatch.setattr(module, "attach_terminal_fallback_execution_receipt", lambda *args, **kwargs: None)


@pytest.mark.parametrize(
    "year,month,day,hour,minute",
    [
        (2026, 12, 7, 20, 30),   # overnight session on a 23/5 weekday
        (2026, 12, 8, 3, 0),     # overnight session after midnight
        (2026, 12, 7, 16, 0),    # regular close
        (2026, 11, 27, 13, 0),   # half-day close
    ],
)
def test_run_route_refuses_closed_session_before_strategy(
    strategy_module_factory, monkeypatch, year, month, day, hour, minute
):
    module = _route_module(strategy_module_factory, monkeypatch, IBKR_FORCE_RUN="false")
    monkeypatch.setenv("IBKR_FORCE_RUN", "false")
    _freeze_clock(monkeypatch, _FrozenClock.at(year, month, day, hour, minute))
    reports, notifications, invoked = [], [], []

    def fail_if_called(**_kwargs):
        invoked.append("strategy")
        raise AssertionError("A closed market must not execute the strategy cycle")

    _stub_route_side_effects(module, monkeypatch, reports, notifications)
    monkeypatch.setattr(module, "run_strategy_core", fail_if_called)

    with module.app.test_request_context("/run", method="POST"):
        body, status = module.handle_request()

    assert (body, status) == ("Market Closed", 200)
    assert invoked == []
    assert notifications == []
    assert len(reports) == 1
    assert reports[0]["status"] == "skipped"
    assert reports[0]["diagnostics"]["skip_reason"] == "market_closed"


@pytest.mark.parametrize(
    "year,month,day,admit_hour,admit_minute,close_hour,close_minute",
    [
        (2026, 12, 7, 15, 59, 16, 0),
        (2026, 11, 27, 12, 59, 13, 0),
    ],
    ids=["regular-session-close", "half-day-close"],
)
def test_cycle_admitted_before_close_is_refused_at_submission(
    strategy_module_factory,
    monkeypatch,
    year,
    month,
    day,
    admit_hour,
    admit_minute,
    close_hour,
    close_minute,
):
    module = _route_module(strategy_module_factory, monkeypatch, IBKR_FORCE_RUN="false")
    clock = _FrozenClock.at(year, month, day, admit_hour, admit_minute, 59)
    _freeze_clock(monkeypatch, clock)
    _freeze_session_guard_clock(monkeypatch, clock)
    _restore_production_calendar(monkeypatch)
    reports, notifications, events = [], [], []
    broker = _BrokerDouble()

    def fake_strategy(**_kwargs):
        events.append(("cycle", cloud_run.is_market_open_now()))
        clock.advance_to(close_hour, close_minute, 1)
        _submit_market_order(broker)
        events.append(("submit", cloud_run.is_market_open_now()))

    _stub_route_side_effects(module, monkeypatch, reports, notifications)
    monkeypatch.setattr(module, "run_strategy_core", fake_strategy)

    with module.app.test_request_context("/run", method="POST"):
        body, status = module.handle_request()

    # Admission happened while open; the submit after the close is refused
    # before the broker double sees the order.
    assert events == [("cycle", True)]
    assert broker.placed == []
    assert notifications == []
    assert (body, status) == ("Market Closed", 200)
    assert len(reports) == 1
    assert reports[0]["status"] == "skipped"
    assert reports[0]["diagnostics"]["skip_reason"] == "FUSE_SESSION_BLOCKED"


def test_route_records_calendar_failure_at_submission(
    strategy_module_factory, monkeypatch
):
    module = _route_module(strategy_module_factory, monkeypatch, IBKR_FORCE_RUN="false")
    clock = _FrozenClock.at(2026, 12, 7, 12, 0)
    _freeze_clock(monkeypatch, clock)
    _freeze_session_guard_clock(monkeypatch, clock)
    _restore_production_calendar(monkeypatch)
    monkeypatch.setenv("IBKR_MARKET_CALENDAR", "NOT-A-REGISTERED-CALENDAR")
    reports, notifications = [], []
    broker = _BrokerDouble()

    def fake_strategy(**_kwargs):
        _submit_market_order(broker)

    _stub_route_side_effects(module, monkeypatch, reports, notifications)
    monkeypatch.setattr(module, "run_strategy_core", fake_strategy)

    with module.app.test_request_context("/run", method="POST"):
        body, status = module.handle_request()

    assert broker.placed == []
    assert notifications == []
    # An unresolved calendar is not evidence that the market is closed.
    assert body != "Market Closed"
    assert body == "Session Unavailable - calendar_unresolved"
    assert (body, status) == ("Session Unavailable - calendar_unresolved", 200)
    assert len(reports) == 1
    assert reports[0]["status"] == "skipped"
    assert reports[0]["diagnostics"]["skip_reason"] == "calendar_unresolved"
    assert reports[0]["diagnostics"]["session_guard_reason"] == "calendar_unresolved"
    assert "calendar" in reports[0]["diagnostics"]["session_guard_message"]


def test_route_records_invalid_session_clock_without_reporting_market_closed(
    strategy_module_factory, monkeypatch
):
    module = _route_module(strategy_module_factory, monkeypatch, IBKR_FORCE_RUN="false")
    clock = _FrozenClock.at(2026, 12, 7, 12, 0)
    _freeze_clock(monkeypatch, clock)
    _restore_production_calendar(monkeypatch)
    from quant_platform_kit.common import session_guarded_execution_port as guard

    class NaiveDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 7, 12, 0)

    monkeypatch.setattr(guard, "datetime", NaiveDatetime)
    reports, notifications = [], []
    broker = _BrokerDouble()

    def fake_strategy(**_kwargs):
        _submit_market_order(broker)

    _stub_route_side_effects(module, monkeypatch, reports, notifications)
    monkeypatch.setattr(module, "run_strategy_core", fake_strategy)

    with module.app.test_request_context("/run", method="POST"):
        body, status = module.handle_request()

    assert broker.placed == []
    assert notifications == []
    assert body != "Market Closed"
    assert body == "Session Unavailable - SESSION_CLOCK_INVALID"
    assert (body, status) == ("Session Unavailable - SESSION_CLOCK_INVALID", 200)
    assert len(reports) == 1
    assert reports[0]["status"] == "skipped"
    assert reports[0]["diagnostics"]["skip_reason"] == "SESSION_CLOCK_INVALID"
    assert reports[0]["diagnostics"]["session_guard_reason"] == "SESSION_CLOCK_INVALID"
    assert "clock" in reports[0]["diagnostics"]["session_guard_message"]


@pytest.mark.parametrize(
    "year,month,day,hour,minute,second",
    [
        (2026, 12, 7, 16, 0, 1),
        (2026, 11, 27, 13, 0, 1),
    ],
    ids=["regular-session-close", "half-day-close"],
)
def test_submission_after_close_is_refused_without_broker_call(
    monkeypatch, year, month, day, hour, minute, second
):
    _restore_production_calendar(monkeypatch)
    _freeze_session_guard_clock(monkeypatch, _FrozenClock.at(year, month, day, hour, minute, second))
    broker = _BrokerDouble()

    with pytest.raises(SessionGuardRejected) as rejected:
        _submit_market_order(broker)

    assert rejected.value.reason == "FUSE_SESSION_BLOCKED"
    assert broker.placed == []


@pytest.mark.parametrize(
    "year,month,day,admit_hour,admit_minute,close_hour,close_minute",
    [
        (2026, 12, 7, 15, 59, 16, 0),
        (2026, 11, 27, 12, 59, 13, 0),
    ],
    ids=["regular-session-close", "half-day-close"],
)
def test_blocking_qualification_cannot_carry_submit_across_the_close(
    monkeypatch,
    year,
    month,
    day,
    admit_hour,
    admit_minute,
    close_hour,
    close_minute,
):
    """The last-moment check must run after qualification, not just at entry."""

    _restore_production_calendar(monkeypatch)
    clock = _FrozenClock.at(year, month, day, admit_hour, admit_minute, 59)
    _freeze_session_guard_clock(monkeypatch, clock)
    broker = _AdvancingBrokerDouble(
        clock, hour=close_hour, minute=close_minute, second=1
    )

    with pytest.raises(SessionGuardRejected) as rejected:
        _submit_market_order(broker)

    assert rejected.value.reason == "FUSE_SESSION_BLOCKED"
    assert broker.qualified == 1
    assert broker.placed == []


def test_last_moment_check_after_qualification_places_in_session_once(monkeypatch):
    _restore_production_calendar(monkeypatch)
    clock = _FrozenClock.at(2026, 12, 7, 12, 0, 0)
    _freeze_session_guard_clock(monkeypatch, clock)
    broker = _AdvancingBrokerDouble(clock, hour=12, minute=0, second=30)

    report = _submit_market_order(broker)

    assert report.status == "Submitted"
    assert broker.qualified == 1
    assert len(broker.placed) == 1


def test_submission_during_regular_session_reaches_broker_once(monkeypatch):
    _restore_production_calendar(monkeypatch)
    _freeze_session_guard_clock(monkeypatch, _FrozenClock.at(2026, 12, 7, 12, 0))
    broker = _BrokerDouble()

    report = _submit_market_order(broker)

    assert report.status == "Submitted"
    assert len(broker.placed) == 1


def _submission_session(tmp_path, intent_id):
    from quant_platform_kit.common.execution_state import (
        AccountSubmissionSession,
        ExecutionMarkerStore,
    )

    return AccountSubmissionSession(
        ExecutionMarkerStore(local_dir=tmp_path / "journal"),
        broker="ibkr",
        account_id="DU00000001",
        owner_id="synthetic",
        profile="synthetic",
        intent_id=intent_id,
        release_id="2" * 64,
    )


def test_guard_refusal_is_terminal_and_next_in_session_order_proceeds(tmp_path, monkeypatch):
    """A guard refusal must not leave UNKNOWN that blocks the next real order."""

    _restore_production_calendar(monkeypatch)
    _freeze_session_guard_clock(monkeypatch, _FrozenClock.at(2026, 12, 7, 16, 0, 1))
    refused_broker = _BrokerDouble()
    refused_session = _submission_session(tmp_path, "a" * 64)
    refused_order = _market_order_intent("SPY", 1, account_id="DU00000001")
    refused_grant = refused_session.reserve(refused_order)

    with pytest.raises(SessionGuardRejected):
        refused_session.dispatch(
            refused_grant,
            refused_order,
            lambda: _submit_market_order(refused_broker, refused_order),
        )

    assert refused_broker.placed == []
    refused_attempt = refused_session.read_state()["attempts"][refused_grant.attempt_id]
    assert refused_attempt["certainty"] == "TERMINAL"
    observation = refused_attempt["observation"]
    assert observation["status"] == "Rejected"
    assert "reason" not in observation  # account_submission.v1 shape unchanged
    assert observation["broker_order_id"] is None
    assert observation["filled_quantity"] == 0.0

    # Next cycle on the same account journal, now inside the session.
    _freeze_session_guard_clock(monkeypatch, _FrozenClock.at(2026, 12, 7, 12, 0))
    placed_broker = _BrokerDouble()
    placed_session = _submission_session(tmp_path, "b" * 64)
    placed_order = _market_order_intent("SPY", 1, account_id="DU00000001")
    placed_grant = placed_session.reserve(placed_order)

    report = placed_session.dispatch(
        placed_grant,
        placed_order,
        lambda: _submit_market_order(placed_broker, placed_order),
    )

    assert report.status == "Submitted"
    assert len(placed_broker.placed) == 1


def test_guard_refusal_with_settlement_leaves_no_unsettled_pending(tmp_path, monkeypatch):
    """A refused submit must not leave an id-less pending settlement record."""

    from interactive_brokers_platform.application.order_settlement import (
        SettlementStore,
        settlement_summary,
        settle_pending,
        track_submission,
    )
    from quant_platform_kit.common.execution_state import ExecutionMarkerStore

    _restore_production_calendar(monkeypatch)
    _freeze_session_guard_clock(monkeypatch, _FrozenClock.at(2026, 12, 7, 16, 0, 1))
    broker = _BrokerDouble()
    store = SettlementStore(
        ExecutionMarkerStore(local_dir=tmp_path / "journal"),
        account_id="DU00000001",
        profile="synthetic",
    )
    intent = _market_order_intent("SPY", 1, account_id="DU00000001")

    with pytest.raises(SessionGuardRejected):
        track_submission(
            broker,
            intent,
            submit=lambda b: _submit_market_order(b, intent),
            store=store,
            attempt_id="c" * 64,
            source_run_id="synthetic-run",
        )

    assert broker.placed == []
    summary = settlement_summary(store)
    assert summary["orders_submitted"] == []
    assert summary["orders_pending"] == []
    assert summary["execution_status"] == "completed"
    record = store.records()[0]
    assert record["submitted"] is False
    assert record["not_submitted_reason"] == "FUSE_SESSION_BLOCKED"
    result = settle_pending(store, broker, resolver=lambda *a, **k: pytest.fail("no broker read"))
    assert result["orders_pending"] == []


def test_force_run_flag_does_not_authorize_night_submission(monkeypatch):
    monkeypatch.setenv("IBKR_FORCE_RUN", "true")
    monkeypatch.setenv("QSL_IBKR_FORCE_RUN", "true")
    _restore_production_calendar(monkeypatch)
    _freeze_session_guard_clock(monkeypatch, _FrozenClock.at(2026, 12, 7, 20, 30))
    broker = _BrokerDouble()

    with pytest.raises(SessionGuardRejected) as rejected:
        _submit_market_order(broker)

    assert rejected.value.reason == "FUSE_SESSION_BLOCKED"
    assert broker.placed == []


def test_calendar_failure_refuses_submission_without_broker_call(monkeypatch):
    _restore_production_calendar(monkeypatch)
    _freeze_session_guard_clock(monkeypatch, _FrozenClock.at(2026, 12, 7, 12, 0))
    monkeypatch.setenv("IBKR_MARKET_CALENDAR", "NOT-A-REGISTERED-CALENDAR")
    broker = _BrokerDouble()

    with pytest.raises(SessionGuardRejected) as rejected:
        _submit_market_order(broker)

    assert rejected.value.reason == "calendar_unresolved"
    assert broker.placed == []


def test_invalid_session_clock_refuses_submission_without_broker_call(monkeypatch):
    from quant_platform_kit.common import session_guarded_execution_port as guard

    class NaiveDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 7, 12, 0)

    monkeypatch.setattr(guard, "datetime", NaiveDatetime)
    broker = _BrokerDouble()

    with pytest.raises(SessionGuardRejected) as rejected:
        _submit_market_order(broker)

    assert rejected.value.reason == "SESSION_CLOCK_INVALID"
    assert broker.placed == []


def test_force_run_admits_cycle_but_never_authorizes_night_submission(
    strategy_module_factory, monkeypatch
):
    module = _route_module(
        strategy_module_factory,
        monkeypatch,
        IBKR_FORCE_RUN="true",
        QSL_IBKR_FORCE_RUN="true",
    )
    monkeypatch.setenv("IBKR_FORCE_RUN", "true")
    monkeypatch.setenv("QSL_IBKR_FORCE_RUN", "true")
    clock = _FrozenClock.at(2026, 12, 7, 20, 30)
    _freeze_clock(monkeypatch, clock)
    _freeze_session_guard_clock(monkeypatch, clock)
    _restore_production_calendar(monkeypatch)
    reports, notifications, invoked = [], [], []
    broker = _BrokerDouble()

    def fake_strategy(**_kwargs):
        invoked.append("strategy")
        _submit_market_order(broker)

    _stub_route_side_effects(module, monkeypatch, reports, notifications)
    monkeypatch.setattr(module, "run_strategy_core", fake_strategy)

    with module.app.test_request_context("/run", method="POST"):
        body, status = module.handle_request()

    # Force-run keeps its admission meaning (the cycle runs) but the guard has
    # no bypass, so the night submission is refused and recorded as skipped.
    assert invoked == ["strategy"]
    assert broker.placed == []
    assert notifications == []
    assert (body, status) == ("Market Closed", 200)
    assert len(reports) == 1
    assert reports[0]["status"] == "skipped"
    assert reports[0]["diagnostics"]["skip_reason"] == "FUSE_SESSION_BLOCKED"


def test_route_keeps_partial_submission_and_exact_refusal_reason(
    strategy_module_factory, monkeypatch
):
    from interactive_brokers_platform.application.cycle_result import StrategyCycleResult

    module = _route_module(
        strategy_module_factory,
        monkeypatch,
        IBKR_FORCE_RUN="false",
        IBKR_DRY_RUN_ONLY="false",
    )
    clock = _FrozenClock.at(2026, 12, 7, 12, 0)
    _freeze_clock(monkeypatch, clock)
    _restore_production_calendar(monkeypatch)
    reports, notifications = [], []
    execution_summary = {
        "execution_status": "executed",
        "no_op_reason": "FUSE_SESSION_BLOCKED",
        "session_guard_rejected": "FUSE_SESSION_BLOCKED",
        "orders_submitted": [
            {
                "symbol": "SPY",
                "side": "buy",
                "quantity": 1,
                "status": "Submitted",
                "broker_order_id": "1",
                "filled_quantity": 0.0,
                "average_fill_price": 0.0,
            }
        ],
        "orders_pending": [],
        "orders_filled": [],
        "orders_partially_filled": [],
        "orders_skipped": [],
        "option_orders_submitted": [],
        "option_orders_pending": [],
        "option_orders_filled": [],
        "option_orders_partially_filled": [],
        "skipped_reasons": ["session_guard_rejected:FUSE_SESSION_BLOCKED"],
    }

    def partial_cycle(**_kwargs):
        return StrategyCycleResult(
            result="Partially submitted - FUSE_SESSION_BLOCKED",
            execution_summary=execution_summary,
            reconciliation_record={"orders_submitted": execution_summary["orders_submitted"]},
        )

    original_build_report = module.build_execution_report

    def build_attested_report(log_context, **kwargs):
        built = original_build_report(log_context, **kwargs)
        built["runtime_release_receipt"] = {
            "attestation_state": "self_attested",
            "strategy_release": {"strategy_revision": "a" * 40},
        }
        return built

    _stub_route_side_effects(module, monkeypatch, reports, notifications)
    monkeypatch.setattr(module, "build_execution_report", build_attested_report)
    monkeypatch.setattr(module, "run_strategy_core", partial_cycle)

    with module.app.test_request_context("/run", method="POST"):
        body, status = module.handle_request()

    assert (body, status) == ("Partially submitted - FUSE_SESSION_BLOCKED", 200)
    assert len(reports) == 1
    report = reports[0]
    assert report["status"] == "ok"
    assert report["summary"]["orders_submitted_count"] == 1
    assert report["summary"]["no_op_reason"] == "FUSE_SESSION_BLOCKED"
    assert report["diagnostics"]["skip_reason"] == "FUSE_SESSION_BLOCKED"
    assert report["diagnostics"]["session_guard_reason"] == "FUSE_SESSION_BLOCKED"
    assert "partially" not in report["diagnostics"]["session_guard_message"].lower()
    assert "Earlier orders were already submitted" in report["diagnostics"]["session_guard_message"]
    # The fallback must not overwrite the receipt with no_action.
    assert report["execution_receipt"]["outcome"] == "submitted"
    assert report["execution_receipt"]["broker_confirmation"] == "not_observed"


def test_cancel_after_close_reaches_broker_double(monkeypatch):
    _freeze_session_guard_clock(monkeypatch, _FrozenClock.at(2026, 12, 7, 20, 30))
    calls = []

    class Delegate:
        def submit_order(self, order):
            raise AssertionError("cancel test must not submit an order")

        def cancel_order(self, order_id):
            calls.append(order_id)
            return "cancelled"

    guarded = SessionGuardedExecutionPort(Delegate())

    assert guarded.cancel_order("order-1") == "cancelled"
    assert calls == ["order-1"]


def test_partially_filled_then_cancelled_order_counts_as_cycle_evidence():
    from interactive_brokers_platform.application import _execution_rebalance as rebalance
    from quant_platform_kit.execution import SessionGuardRejected

    summary = {
        "orders_skipped": [
            {"symbol": "QQQ", "broker_order_id": "1001", "filled_quantity": 1.0,
             "reason": "cancelled"}
        ],
        "skipped_reasons": [],
    }
    outcome = rebalance._session_guard_refusal_outcome(
        summary, [], SessionGuardRejected("FUSE_SESSION_BLOCKED"), buying_power=0.0
    )
    assert outcome is not None
    assert outcome.session_guard_rejected == "FUSE_SESSION_BLOCKED"

    nothing_reached_broker = {
        "orders_skipped": [{"symbol": "QQQ", "broker_order_id": None, "filled_quantity": 0,
                            "reason": "submit_failed"}],
        "skipped_reasons": [],
    }
    assert rebalance._session_guard_refusal_outcome(
        nothing_reached_broker, [], SessionGuardRejected("FUSE_SESSION_BLOCKED"), buying_power=0.0
    ) is None
