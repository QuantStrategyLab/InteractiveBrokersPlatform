"""Offline recovery across fresh Gateway connections, using synthetic account data."""

from copy import copy
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
import json
from types import SimpleNamespace

from ib_insync import IB
import pytest
from quant_platform_kit.common import _account_run_lease as leases

from interactive_brokers_platform.application.v2_pilot_baseline import load
from interactive_brokers_platform.application.v2_pilot_bound_guard import _BoundGuard
from interactive_brokers_platform.application.v2_pilot_decision import PilotPlanning
from interactive_brokers_platform.application.v2_pilot_run_lease import PilotSession
from tests import test_v2_pilot_trend as trend
from tests.test_v2_pilot_config import LIMITS, NOW
from tests.test_v2_pilot_initial_build import prices as prices  # noqa: F401
from tests.test_v2_pilot_lease_recovery import Crash, _connection, _state
from tests.test_v2_pilot_requote import _closed, _restart, _tick, _working

JAN = NOW.replace(year=2027, month=1, day=4)


def _pilot(monkeypatch, prices, **kwargs):
    return trend._pilot(monkeypatch, prices, automatic=True, approval=dict(LIMITS, risk_tier="LOSS_LIMIT_30"),
                        trend=dict(trend.TREND, shy_floor_bps=1000), **kwargs)


@pytest.mark.parametrize("overnight", [False, True])
def test_partial_cancel(monkeypatch, prices, overnight):
    p = _pilot(monkeypatch, prices)
    _tick(p, 60)
    assert trend._run(p).evidence.smoke
    trend._fill(p)
    _restart(p)
    _tick(p, 59)
    assert trend._run(p).evidence.submitted
    _, order = p.ib.writes[-1]
    quantity = order.totalQuantity
    assert quantity > 3
    order.totalQuantity = 3
    trend._fill(p)
    order.totalQuantity = quantity
    _restart(p)
    _tick(p, 301)
    _working(p, 3)
    assert trend._run(p).status == "completed"
    assert len(p.ib.cancels) == 1
    _restart(p)
    _closed(p, 3)
    p.ib.reqCompletedOrders(False)
    if overnight:
        trend._roll(p, JAN, retain=True, pnl=0)
    else:
        _tick(p, 60)
        result = trend._run(p)
        assert result.status == "completed", result.reasons
        assert _state(p).filled_turnover_usd == sum(
            Decimal(str(row.execution.price)) * row.execution.shares for row in p.ib.executions)
    assert not _state(p).pending and len(p.ib.writes) == 2


def test_timeout_before_first_answer(monkeypatch, prices):
    p = _pilot(monkeypatch, prices)
    _tick(p, 60)
    sdk = IB()
    sdk.wrapper.clientId = 1
    sdk.client.getReqId = lambda: 7
    sdk.client.placeOrder = lambda *args: None

    def place(contract, order):
        trade = sdk.placeOrder(contract, order)
        p.ib.writes.append((contract, order))
        assert trade.orderStatus.clientId == 0 and order.clientId == 1
        return trade

    p.ib.placeOrder = place
    p.ib.waitOnUpdate = lambda **kwargs: False
    trend._run(p)
    assert len(p.ib.writes) == len(_state(p).pending) == 1
    ack, = (json.loads(v)["metadata"] for k, v in p.objects.items() if k.endswith("/pilot_ack.json"))
    assert "acknowledged_at" not in ack
    assert all(identity[1:3] == [1, 7] for identity in ack["identities"])
    _restart(p)
    p.ib.writes[-1][1].permId = 21
    _closed(p)
    _tick(p, 60)
    assert (21, 1, 7) in p.runtime.read_order_keys()
    trend._run(p)
    assert not _state(p).pending and len(p.ib.writes) == 1


@pytest.mark.parametrize("completed", [True, False])
def test_resolution_after_crash(monkeypatch, prices, completed):
    p = _pilot(monkeypatch, prices, gap=10800)
    _connection(p)
    monkeypatch.setattr(leases, "utc_now_iso", lambda: p.ib.now.isoformat())
    _tick(p, 60)
    assert trend._run(p).evidence.smoke
    trend._fill(p)
    _closed(p, 1, "Filled")
    p.runtime = replace(p.runtime, _working={})
    resolve = PilotSession._resolve_pilot_unknown

    def lost(self, *args):
        resolve(self, *args)
        raise Crash

    _tick(p, 60)
    with monkeypatch.context() as mp:
        mp.setattr(PilotSession, "_resolve_pilot_unknown", lost)
        with pytest.raises(Crash):
            trend._run(p)
    prior, = _state(p).pending
    _restart(p)
    _connection(p)
    if completed:
        _closed(p, 1, "Filled")
    _tick(p, 3901)
    trend._run(p)
    assert all(item.reservation_id != prior.reservation_id for item in _state(p).pending)
    assert _state(p).filled_turnover_usd == Decimal(str(p.ib.writes[0][1].lmtPrice))
    assert sum(o.orderRef == prior.attempt_id for _, o in p.ib.writes) == 1


def _loss(p, loss):
    p.ib.values["NetLiquidation"].value = str(2000 - loss)
    p.ib.values["UnrealizedPnL"].value = str(-loss)


def _assert_reading(p, loss, initial_orders):
    state = _state(p)
    assert not state.history.get("disputed")
    assert bool(state.daily_latched_at) == bool(loss)
    assert bool(state.max_loss_latched_at) == bool(loss)
    if loss:
        _loss(p, 0)
        _tick(p, 60)
        trend._run(p)
        assert _state(p).daily_latched_at and _state(p).max_loss_latched_at
    assert len(p.ib.writes) == initial_orders + int(not loss)


def _disconnect_on_confirmation(mp, ib, method):
    original = getattr(ib, method)
    calls = []

    def second(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise ConnectionError
        return original(*args, **kwargs)

    mp.setattr(ib, method, second)
    return calls


@pytest.mark.parametrize("before,loss,disconnect", [(0, 0, False), (0, 60, False), (60, 0, False), (60, 0, True)])
def test_late_commission(monkeypatch, prices, before, loss, disconnect):
    p = _pilot(monkeypatch, prices)
    trend._roll(p, JAN, pnl=0)
    p.ib.now = p.ib.now.replace(microsecond=0)
    _tick(p, 60)
    assert trend._run(p).evidence.smoke
    trend._fill(p)
    row, = p.ib.executions
    report = row.commissionReport
    row.commissionReport = SimpleNamespace(execId="")
    _loss(p, before)
    if disconnect:
        _disconnect_on_confirmation(monkeypatch, p.ib, "reqPositions")

    def deliver(seconds):
        assert len(p.ib.writes) == 1 and _state(p).pending
        _tick(p, seconds)
        row.commissionReport = report
        _loss(p, loss)

    p.runtime = replace(p.runtime, sleep=deliver, _working={})
    _tick(p, 60)
    trend._run(p)
    assert row.commissionReport == report
    _tick(p, 60)
    trend._run(p)
    _assert_reading(p, before or loss, 1)


@pytest.mark.parametrize("before,loss,method", [
    (0, 0, "reqPositions"), (0, 60, "reqPositions"), (60, 0, "reqPositions"),
    (0, 0, "reqExecutions"), (0, 0, "reqAllOpenOrders"),
])
def test_roll_restart(monkeypatch, prices, before, loss, method):
    p = _pilot(monkeypatch, prices)
    _loss(p, before)
    with monkeypatch.context() as mp:
        calls = _disconnect_on_confirmation(mp, p.ib, method)
        with pytest.raises(AssertionError, match="PILOT_BASELINE_OWNER_REVIEW_REQUIRED"):
            trend._roll(p, JAN, pnl=0)
    assert len(calls) == 2 and not p.ib.writes
    _restart(p)
    _loss(p, loss)
    trend.roll._next(p, p.runtime.read_flex(), start=p.ib.now + timedelta(seconds=59))
    trend._run(p)
    assert load(p.ns.baseline_state)[0].baseline.trade_date == JAN.date()
    _tick(p, 60)
    trend._run(p)
    _assert_reading(p, before or loss, 0)


@pytest.mark.parametrize("milliseconds", [1, 2])
def test_expiry_in_final_calculation(monkeypatch, prices, milliseconds):
    p = _pilot(monkeypatch, prices, expiry="2026-12-31T15:01:01Z")
    _tick(p, 60)
    p.ib.now += timedelta(milliseconds=999)
    p.ib.reqCurrentTime = lambda: p.ib.now.replace(microsecond=0)
    confirm = PilotPlanning.confirm

    def last_calculation(self, *args):
        p.ib.now += timedelta(milliseconds=milliseconds)
        return confirm(self, *args)

    monkeypatch.setattr(PilotPlanning, "confirm", last_calculation)
    result = trend._run(p)
    assert p.ib.now.second == 1
    assert result.status == "blocked" and not p.ib.writes and not _state(p).pending


def test_dividend_after_sale(monkeypatch, prices):
    p = trend._pilot(monkeypatch, prices, automatic=True,
                     approval=dict(LIMITS, risk_tier="LOSS_LIMIT_40", lambda_ref=.90),
                     trend=dict(trend.TREND, shy_floor_bps=1000))
    trend._roll(p, JAN, pnl=0)
    p.ib.now = p.ib.now.replace(microsecond=0)
    _tick(p, 60)
    assert trend._run(p).evidence.smoke
    assert p.ib.writes[-1][0].symbol == "DBMF"
    trend._fill(p)
    trend._roll(p, JAN.replace(day=5), pnl=0, retain=True)
    p.ib.executions = []
    feb = JAN.replace(month=2, day=1)
    for series in prices.values():
        series.update({day: 100. for day in trend.history.sessions(feb.date()) if day >= JAN.date()})
    end = trend.history.signal_date_for(feb.date())
    prices["SPY"][end] = 120.
    prices["XLK"][end] = 110.
    trend._roll(p, feb, pnl=0)
    _tick(p, 60)
    p.ib.now = p.ib.now.replace(microsecond=0) + timedelta(seconds=1)
    _tick(p, 0)
    assert trend._run(p).evidence.submitted
    contract, order = p.ib.writes[-1]
    assert contract.symbol == "DBMF" and order.action == "SELL"
    trend._fill(p)
    trend._roll(p, feb.replace(day=2), pnl=0, retain=True)
    assert not p.ib.positions
    p.ib.executions = []
    before = load(p.ns.baseline_state)[0].baseline
    assert before.last_held["DBMF"] == feb.date()
    report = trend.report

    for pnl, (target, paid) in enumerate(((3, "130000"), (5, "070000"), (9, "170000")), 1):
        def statement(*args, **kwargs):
            flex = report(*args, **kwargs)
            end = kwargs["end"]
            data = flex.content.replace(f"{end};130000".encode(), f"{end};{paid}".encode())
            if target != 3:
                previous = f'reportDate="{before.trade_date:%Y%m%d}" total="{2000 + pnl}"'.encode()
                data = data.replace(previous, previous.replace(str(2000 + pnl).encode(), str(1999 + pnl).encode()))
            return replace(flex, content=data)

        monkeypatch.setattr(trend, "report", statement)
        trend._roll(p, feb.replace(day=target), dividend=True, pnl=pnl)
        after = load(p.ns.baseline_state)[0].baseline
        assert after.cash_usd == before.cash_usd + 1 and after.flow == before.flow
        before = after


def _retry_roll(p):
    _restart(p)
    trend.roll._next(p, p.runtime.read_flex(), start=p.ib.now + timedelta(seconds=59))
    assert trend._run(p).status == "completed"
    assert load(p.ns.baseline_state)[0].baseline.trade_date == p.ib.now.date()


def _rerun(p, count=2):
    for _ in range(count):
        _tick(p, 60)
        trend._run(p)
    return _state(p)


@pytest.mark.parametrize("roll,early", [(True, False), (False, False), (False, True)])
def test_account_disconnect(monkeypatch, prices, roll, early):
    p = _pilot(monkeypatch, prices)
    original = p.ib.reqAccountUpdates

    def disconnect(account):
        if not early:
            original(account)
        raise ConnectionError

    with monkeypatch.context() as mp:
        mp.setattr(p.ib, "reqAccountUpdates", disconnect)
        if roll:
            with pytest.raises(AssertionError):
                trend._roll(p, JAN, pnl=0)
        else:
            _tick(p, 60)
            assert trend._run(p).status == "blocked"
    values = _state(p).history["sample"]["values"]
    assert Decimal(values["NetLiquidation"]).is_finite() != early and not p.ib.writes
    if roll:
        _retry_roll(p)
    else:
        _restart(p)
    assert not _rerun(p).history.get("disputed") and p.ib.writes


@pytest.mark.parametrize("cash_delta", [0, 1])
@pytest.mark.parametrize("symbol,proven", [("SHY", True), ("QLD", True), ("SHY", False)])
def test_interrupted_loss_cash_update(monkeypatch, prices, cash_delta, symbol, proven):
    p = _pilot(monkeypatch, prices)
    _tick(p, 60)
    trend._manual(p, symbol, 25, "manual-a")
    _tick(p, 60)
    p.books[symbol] = 17.60
    _loss(p, 60)
    if not proven:
        p.ib.values["UnrealizedPnL"].value = "0"
    original = p.ib.reqAccountUpdates

    def partial(account):
        cash = p.ib.values["TotalCashValue"]
        stale = copy(cash)
        stale.value = str(Decimal(cash.value) + cash_delta)
        with monkeypatch.context() as mp:
            mp.setitem(p.ib.values, "TotalCashValue", stale)
            original(account)

    with monkeypatch.context() as mp:
        mp.setattr(p.ib, "reqAccountUpdates", partial)
        _disconnect_on_confirmation(mp, p.ib, "reqPositions")
        with pytest.raises(AssertionError):
            trend._roll(p, JAN, pnl=0)
    sample = _state(p).history["sample"]
    assert Decimal(sample["values"]["NetLiquidation"]) == 1940
    p.books[symbol] = 20.
    _loss(p, 0)
    _retry_roll(p)
    state = _rerun(p)
    assert all(order.action != "BUY" for _, order in p.ib.writes)
    if proven:
        assert state.daily_latched_at and state.max_loss_latched_at
    else:
        assert sample in state.history["disputed"]


def test_first_breach_order(monkeypatch, prices):
    p = _pilot(monkeypatch, prices)
    _tick(p, 60)
    trend._manual(p, "QLD", 25, "manual-a")
    _tick(p, 60)
    p.books["QLD"] = 17.2
    _loss(p, 70)
    with monkeypatch.context() as mp:
        _disconnect_on_confirmation(mp, p.ib, "reqPositions")
        with pytest.raises(AssertionError):
            trend._roll(p, JAN, pnl=0)
    first = datetime.fromisoformat(_state(p).history["sample"]["at"])
    _restart(p)
    p.books["QLD"] = 20
    _loss(p, 0)
    trend.roll._next(p, p.runtime.read_flex(), start=p.ib.now + timedelta(seconds=59))
    with monkeypatch.context() as mp:
        _disconnect_on_confirmation(mp, p.ib, "reqExecutions")
        assert trend._run(p).status == "blocked"
    p.books["QLD"] = 17.8
    _loss(p, 55)
    _retry_roll(p)
    state = _state(p)
    assert state.daily_latched_at == state.max_loss_latched_at == first
    assert Decimal(state.history["breach"]["pnl"]) == -70


def _first_fill(p):
    _tick(p, 60)
    assert trend._run(p).evidence.smoke
    trend._fill(p)
    return p.ib.executions[0]


@pytest.mark.parametrize("crash", [True, False], ids=["crash", "confirmed_flow"])
def test_commission_recovery(monkeypatch, prices, crash):
    p = _pilot(monkeypatch, prices, gap=10800)
    trend._roll(p, JAN, pnl=0)
    p.ib.now = p.ib.now.replace(microsecond=0)
    if crash:
        _connection(p)
        monkeypatch.setattr(leases, "utc_now_iso", lambda: p.ib.now.isoformat())
    else:
        for key in ("TotalCashValue", "NetLiquidation", "SettledCash"):
            p.ib.values[key].value = "2100"
        _rerun(p, 1)
    row = _first_fill(p)
    fee = row.commissionReport
    row.commissionReport = SimpleNamespace(execId="")

    def deliver(seconds):
        assert len(p.ib.writes) == 1
        _tick(p, seconds)
        row.commissionReport = fee

    p.runtime = replace(p.runtime, sleep=deliver, _working={})
    if crash:
        def interrupt(*args):
            raise Crash

        with monkeypatch.context() as mp:
            mp.setattr(_BoundGuard, "_finish_sample", interrupt)
            with pytest.raises(Crash):
                _rerun(p, 1)
        assert _state(p).history["sample"]["operation"]
        _restart(p)
        _connection(p)
        deliver(3901)
    else:
        assert Decimal(_state(p).history["confirmed"]) == 100
    assert not _rerun(p, 3).history.get("disputed") and len(p.ib.writes) > 1


def test_overnight_fee(monkeypatch, prices):
    p = _pilot(monkeypatch, prices)
    row = _first_fill(p)
    _closed(p, 1, "Filled")
    fee = row.commissionReport
    row.commissionReport = SimpleNamespace(execId="")
    calls = []

    def fills():
        calls.append(1)
        if len(calls) == 2:
            row.commissionReport = fee
        return [row]

    with monkeypatch.context() as mp:
        mp.setattr(p.ib, "fills", fills)
        with pytest.raises(AssertionError):
            trend._roll(p, JAN, pnl=0, retain=True)
    assert len(calls) == 2
    _restart(p)
    _closed(p, 1, "Filled")
    trend.roll._next(p, p.runtime.read_flex(), start=p.ib.now + timedelta(seconds=59))
    assert trend._run(p).status == "completed" and not _state(p).pending
    assert not _rerun(p).history.get("disputed") and len(p.ib.writes) > 1


@pytest.mark.parametrize("missing_fee", [False, True])
def test_inflight_partial(monkeypatch, prices, missing_fee):
    p = _pilot(monkeypatch, prices)
    trend._roll(p, JAN, pnl=0)
    p.ib.now = p.ib.now.replace(microsecond=0)
    _first_fill(p)
    _restart(p)
    _tick(p, 59)
    assert trend._run(p).evidence.submitted
    order = p.ib.writes[-1][1]
    assert order.totalQuantity > 3

    def partial(qty):
        with monkeypatch.context() as mp:
            mp.setattr(order, "totalQuantity", qty)
            trend._fill(p)
        return p.ib.executions[-1]

    row = partial(1)
    fee = row.commissionReport
    if missing_fee:
        row.commissionReport = SimpleNamespace(execId="")
    _restart(p)
    _working(p, 1)
    original = p.ib.reqPositions
    calls = []

    def read():
        calls.append(1)
        if len(calls) == 2:
            last = partial(2)
            last.execution.execId = last.commissionReport.execId = "third"
            _working(p, 3)
            row.commissionReport = fee
        return original()

    with monkeypatch.context() as mp:
        mp.setattr(p.ib, "reqPositions", read)
        assert _rerun(p, 1).pending
    _restart(p)
    _working(p, 3)
    _tick(p, 301)
    trend._run(p)
    assert len(p.ib.cancels) == 1
    _restart(p)
    _closed(p, 3)
    assert not _rerun(p, 3).history.get("disputed") and len(p.ib.writes) == 3
