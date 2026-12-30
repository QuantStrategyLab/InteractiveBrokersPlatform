"""Ambiguous readings: a money movement is no loss, and a proven loss is never lost."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from quant_platform_kit.common.pilot_reservations import _parse
from quant_platform_kit.risk.central_halt import build_halt_marker

from interactive_brokers_platform.application.v2_pilot_bound_guard import _replay, _revised
from tests import pilot_live_support as support
from tests.test_v2_pilot_automatic import _approval, _fund, _window
from tests.test_v2_pilot_config import NOW
from tests.test_v2_pilot_facts import DAY, PRIOR, FakeIB, collect, make_guard
from tests.test_v2_pilot_initial_build import prices as prices  # noqa: F401
from tests.test_v2_pilot_trend import _after_binding, _fill, _pilot, _roll, _run, _tick


@pytest.fixture
def book(tmp_path):
    raw, limits = _approval()
    guard = make_guard(tmp_path, lambda: NOW)
    guard._limits, guard._load_record = limits, lambda: raw
    guard.initialize(approval_id=limits.approval_id, facts=collect(FakeIB()).risk)
    return guard.read_state(), limits, replace(PRIOR, ledger=dict(flow="0", entries={}))


def _dispute(state, **values):
    state.history["disputed"] = [dict(day=DAY.isoformat(), values=values, at=NOW.isoformat())]
    return state


def test_halt_during_the_last_position_read_stops_the_order(monkeypatch, prices):
    p = _pilot(monkeypatch, prices, automatic=True)
    _tick(p, 60)
    halted = build_halt_marker(halted=True, reason="MANUAL", updated_at=p.ib.now)

    def positions():
        p.halt = halted
        p.ib.now += timedelta(seconds=2)
        return p.ib.positions

    _after_binding(monkeypatch, lambda: setattr(p.ib, "reqPositions", positions))
    result = _run(p)
    assert result.status == "blocked" and p.halt is halted and not p.ib.writes


def test_conflicting_result_keeps_the_equity_loss(monkeypatch, prices):
    p = _pilot(monkeypatch, prices, automatic=True)
    _tick(p, 60)
    store = support.GcsPilotCapStateStore(p.ns.capital_state)
    p.ib.values["NetLiquidation"].value = "1900"
    p.ib.dual_updates("UnrealizedPnL", "-100", "-100.01")
    assert _run(p).status == "blocked" and not p.ib.writes
    sample, = _parse(store.load()[0]).history["disputed"]
    assert sample["values"]["NetLiquidation"] == "1900"
    del p.ib.reqAccountUpdates
    p.ib.values["NetLiquidation"].value = "2000"
    p.ib.values["UnrealizedPnL"].value = "0"
    _roll(p, NOW.replace(year=2027, month=1, day=4), pnl=0)
    assert D(_parse(store.load()[0]).history["breach"]["pnl"]) == -100


def test_loss_shown_by_both_readings_counts_at_once(book):
    state, limits, old = book
    _dispute(state, NetLiquidation="940", RealizedPnL="0", UnrealizedPnL="-58")
    state = _replay(state, limits, (old, old, D(1000), D(0)), NOW)
    assert D(state.history["breach"]["pnl"]) == -58 and state.max_loss_latched_at == NOW
    assert state.history["disputed"] and not state.history["ended"]
    for _ in range(3):
        old = replace(old, trade_date=old.trade_date + timedelta(days=1))
        state = _replay(state, limits, (old, old, D(1000), D(0)), NOW)
    assert "disputed" not in state.history and not state.history["ended"]


@pytest.mark.parametrize("fresh, breach", [(800, False), (700, True)])
def test_two_withdrawals_with_late_cash_are_no_loss(book, fresh, breach):
    state, limits, old = book
    entries = {key: [DAY.isoformat(), "-100", "WITH", None] for key in ("a", "b")}
    final = replace(old, ledger=dict(flow="-200", entries=entries))
    _dispute(state, NetLiquidation="800", RealizedPnL="NaN", UnrealizedPnL="NaN", movement="-100")
    state = _replay(state, limits, (old, final, D(fresh), D(-200)), NOW)
    assert "breach" not in state.history
    for _ in range(2):
        final = replace(final, trade_date=final.trade_date + timedelta(days=1))
        state = _replay(state, limits, (final, final, D(fresh), D(-200)), NOW)
    assert "disputed" not in state.history and ("breach" in state.history) == breach


def test_correction_keeps_the_history_of_the_lower_step(book):
    state, limits, old = book
    day = [(DAY + timedelta(days=n)).isoformat() for n in range(4)]
    before = {day[0]: ["1200", "0"], day[1]: ["1000", "0"], day[2]: ["1005", "10"]}
    after = before | {day[2]: ["1004", "9"]}
    state.history.update(step=2, index="0.995", peak="1.2", flow="10", lower_peak="1.05", lower_budget="0.10",
                         breach=dict(day=day[1], reason="drawdown", pnl="0", index="1", budget="0.1"))
    prior = replace(old, ledger=dict(old.ledger, closes=before))
    state = _revised(state, limits, prior, replace(old, ledger=dict(old.ledger, closes=after)), NOW)
    assert D(state.history["lower_peak"]) == D("1.05") and D(state.history["peak"]) == D("1.2")
    assert not state.history["ended"] and D(state.history["index"]) == D(".995")


@pytest.mark.parametrize("order", [(50, 100), (100, 50)])
def test_opening_deposit_is_found_in_any_row_order(order):
    old = replace(PRIOR, ledger=dict(flow="0", entries={}))
    rows = "".join(_fund(DAY, f"dep{value}", value) for value in order)
    closed, = _window(old, rows, 1050, 1050)
    assert closed.ledger["captured"] == ["dep100"] and closed.flow == 50


def test_status_names_the_last_close_and_never_hides_the_risk(monkeypatch, prices):
    from interactive_brokers_platform.application import v2_pilot_ops_status as ops

    p = _pilot(monkeypatch, prices, automatic=True)
    d = SimpleNamespace(namespace=p.ns, registration_sha256=p.runtime.registration_sha256)
    fields = dict(valid_until=dict(value="2027-02-10T00:00:00+00:00"))
    monkeypatch.setattr(ops, "_utc_now", lambda: p.ib.now)

    def status():
        text, _ = support.GcsPilotCapStateStore(p.ns.capital_state).load()
        return ops._schedule(d, _parse(text), fields)["schedule"]

    _tick(p, 60)
    assert _run(p).evidence.smoke and "date" not in status() and status()["step"] == 1
    _fill(p)
    p.ib.values["NetLiquidation"].value = "1980"
    _roll(p, NOW.replace(year=2027, month=1, day=4), retain=True, pnl=-20)
    row = status()
    assert row["date"] == "2026-12-31" and row["drawdown"] == .01 and 0 < row["dd_eff_current"] <= 1
    assert row["book"] is None
    p.ib.executions = []
    _tick(p, 60)
    assert _run(p).status == "completed" and status()["book"] in ("full", "simplified")
    d.registration_sha256 = "0" * 64
    assert "date" not in status() and status()["floor"] == row["floor"]


def test_cash_between_sessions_counts_once_at_the_next_close(monkeypatch):
    from interactive_brokers_platform.application.v2_pilot_facts import _ET
    from tests import test_v2_pilot_automatic as automatic

    old = replace(PRIOR, pilot_start=PRIOR.flex_through, last_held={"DBMF": PRIOR.flex_through},
                  observed_at=NOW.astimezone(_ET).replace(hour=11), ledger=dict(flow="0", entries={}))
    times = ("20261208;160000", "20261208;160001", "20261209;070000", "20261209;170000")
    rows = "".join(
        f'<CashTransaction accountId="{old.account_id}" currency="USD" transactionID="{i}" '
        f'symbol="DBMF" type="Dividends" amount="{2**i}" dateTime="{stamp}"/>' for i, stamp in enumerate(times))
    report = automatic.report(end="20261210", events=f"<CashTransactions>{rows}</CashTransactions><CorporateActions/>")
    monkeypatch.setattr(automatic, "report", lambda: report)
    days = _window(old, "", 1015, 1015, gap=2)
    assert [day.cash_usd for day in days] == [1001, 1007, 1015]


@pytest.mark.parametrize("movement,loss,keep", [("1", 0, True), ("NaN", 19, False), ("NaN", 20, True)])
def test_unexplained_cash_or_disputed_daily_limit_survives_rebound(book, movement, loss, keep):
    from interactive_brokers_platform.application.v2_pilot_bound_guard import _prior_readings

    state, limits, _ = book
    _dispute(state, movement=movement, confirmed="100", NetLiquidation=str(1100 - loss),
             RealizedPnL="0", UnrealizedPnL="0")
    state.history["sample"] = dict(day=DAY.isoformat(), at=(NOW + timedelta(minutes=1)).isoformat(),
                                   values=dict(movement="100", RealizedPnL="0", UnrealizedPnL="0"))
    facts = collect(FakeIB()).risk
    remaining = list(_prior_readings(state, facts, limits))
    assert remaining == ([(state.history["disputed"][0], None)] if keep else [])


def test_pending_lower_daily_limit_and_late_deposit(book):
    from interactive_brokers_platform.application.v2_pilot_bound_guard import _prior_readings

    state, limits, _ = book
    limits = replace(limits, lower_limits=replace(limits.lower_limits, max_daily_loss_usd=D(10)))
    state.history.update(breach=dict(day=PRIOR.flex_through.isoformat()), floor="-90")
    _dispute(state, NetLiquidation="1085", RealizedPnL="0", UnrealizedPnL="-15", movement="NaN")
    state.history["sample"] = dict(day=DAY.isoformat(), at=(NOW + timedelta(minutes=1)).isoformat(),
                                   values=dict(movement="100", RealizedPnL="0", UnrealizedPnL="0"))
    facts = collect(FakeIB()).risk
    facts = replace(facts, exposure=replace(facts.exposure, nav_usd=D(1100)),
                    loss=replace(facts.loss, nav_usd=D(1100), day_net_flow_usd=D(100), pilot_net_flow_usd=D(100)))
    (_, basis), = _prior_readings(state, facts, limits)
    assert basis.pnl == -15 and basis.day_flow == 100


@pytest.mark.parametrize("tag", ["TotalCashValue", "CashBalance"])
def test_failed_cash_download_preserves_loss(tag):
    from interactive_brokers_platform.application.v2_pilot_facts import _account_values

    ib = FakeIB()
    ib.values["NetLiquidation"].value = "930"
    ib.values[tag] = SimpleNamespace(**(vars(ib.values["TotalCashValue"]) | dict(tag=tag)))
    ib.dual_updates(tag, "1000", "1001")
    recorded = []
    with pytest.raises(ValueError):
        _account_values(ib, PRIOR.account_id, NOW, recorded.append, automatic=True)
    sample, = recorded
    assert sample["NetLiquidation"] == 930 and sample["TotalCashValue"].is_nan()
