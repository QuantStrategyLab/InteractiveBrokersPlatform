"""Offline session replay against an independent cash and performance ledger."""

from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal as D
import json
import random
from types import SimpleNamespace
from xml.etree.ElementTree import fromstring

import pytest
from quant_platform_kit.common.pilot_reservations import PilotRecovery
from quant_platform_kit.risk.pilot_execution_limits import permits
from quant_platform_kit.risk.pilot_live_cap import parse_pilot_cap_record

from interactive_brokers_platform.application import v2_pilot_signal_state as states
from interactive_brokers_platform.application.v2_pilot_automatic import mandatory, select_book, sized
from interactive_brokers_platform.application.v2_pilot_baseline import decode, encode
from interactive_brokers_platform.application.v2_pilot_cash_events import PilotFill
from interactive_brokers_platform.application.v2_pilot_flows import booked, movements
from interactive_brokers_platform.application.v2_pilot_signal_state import _scheduled, PilotScalingState
from tests import test_v2_pilot_trend as trend
from tests.pilot_live_support import initial_signal
from tests.test_v2_pilot_config import CAP, LIMITS, NOW, SPEC, config
from tests.test_v2_pilot_facts import ACCOUNT, DAY, PRIOR, FakeIB, collect, make_guard, report
from tests.test_v2_pilot_trend import _book, _document
from tests.test_v2_pilot_initial_build import prices as prices  # noqa: F401


@pytest.mark.parametrize("limit,exposure", [(15, 35), (20, 45), (25, 55), (30, 65), (35, 75), (40, 90)])
@pytest.mark.parametrize("off", [False, True])
def test_loss_limit_month_open(monkeypatch, prices, limit, exposure, off):
    approval = LIMITS | dict(risk_tier=f"LOSS_LIMIT_{limit}", lambda_ref=exposure / 100)
    p = trend._pilot(monkeypatch, prices, automatic=True, approval=approval,
                     trend=trend.TREND | dict(shy_floor_bps=1000))
    args = p.ns.signal_state, p.runtime.registration_sha256, p.tier
    initial, _ = states.load_signal(*args)
    assert states.scaling_decision(initial.scaling).lambda_eff == exposure / 100
    close = initial.trade_date
    prices["SPY"][close] = 120.
    prices["XLK"][close] = 110.
    trend._roll(p, NOW.replace(year=2027, month=1, day=4), pnl=0)
    trend._tick(p, 60)
    result = trend._run(p, off=off)
    assert result.status == "completed" and result.evidence.submitted, result.reasons
    state, _ = states.load_signal(*args)
    assert state.last_rebalance_signal_date == close and state.regime_risk_on
    scaling = states.scaling_decision(state.scaling)
    assert scaling.lambda_eff == exposure / 100 and scaling.dd_eff_current == limit / 100
    for book, targets in state.book["targets"].items():
        used = D(exposure) / (200 if book == "simplified" else 100)
        debit = D(0) if off or used == D(".9") else D(".1")
        assert D(targets.get("DBMF", 0)) == debit
        assert D(targets["SHY"]) == pytest.approx(1 - used - debit, abs=D("1e-12"))
        assert D(targets["SHY"]) >= D(".10")


def test_loss_limit_step_down(monkeypatch, prices):
    p = trend._pilot(monkeypatch, prices, automatic=True, approval=LIMITS | dict(risk_tier="LOSS_LIMIT_30"))
    p.ib.values["NetLiquidation"].value = "1950"
    trend._roll(p, NOW.replace(year=2027, month=1, day=4), pnl=-50)
    state, _ = states.load_signal(p.ns.signal_state, p.runtime.registration_sha256, "LOSS_LIMIT_15")
    assert state.funds["step"] == 2 and states.scaling_decision(state.scaling).lambda_eff == .35


def test_changed_loss_limit_refused_before_orders(monkeypatch, prices):
    from tests.test_v2_pilot_registration import _cap

    p = trend._pilot(monkeypatch, prices, automatic=True, approval=LIMITS | dict(risk_tier="LOSS_LIMIT_30"))
    saved = _cap(p)
    document = "pilot-execution-limits.v1"
    p.tier = "LOSS_LIMIT_40"
    p.docs[document] = json.dumps(json.loads(p.docs[document]) | dict(risk_tier=p.tier, lambda_ref=.9))
    p.runtime = replace(p.runtime, risk_tier=p.tier)
    p.runtime = replace(p.runtime, paper_approval=replace(p.runtime.paper_approval, limits=p.runtime.approved().limits))
    trend._tick(p, 60)
    result = trend._run(p)
    assert result.status == "blocked" and result.reasons == ("PILOT_APPROVAL_INVALID",)
    assert not p.ib.writes and _cap(p) == saved


@pytest.mark.parametrize("floor", [1000, 1500])
def test_signed_floor_in_both_planners(monkeypatch, prices, floor):
    approval = LIMITS | dict(risk_tier="LOSS_LIMIT_30")
    p = trend._pilot(monkeypatch, prices, automatic=True, approval=approval,
                     trend=dict(trend.TREND, shy_floor_bps=floor))
    limits = p.runtime.approved().limits
    core = {"SHY": D(".20"), "SCHD": D(".80")}
    expected = {"SHY": D(floor) / 10000, "DBMF": D(2000 - floor) / 10000, "SCHD": D(".80")}
    plan = trend._plan(core, limits=limits)
    assert plan.is_valid and plan.targets == expected
    targets, eligible, _ = select_book(core, core, sized(_book(), limits, None), limits, False, None)
    assert eligible and targets == expected


def _approval(start=NOW, replaces=None):
    raw = json.loads(CAP)
    raw["steps"].append(dict(step=2, max_capital="1000", max_loss="40"))
    if replaces:
        raw["replaces"] = replaces
    window = dict(signed_at=start.isoformat(), valid_until=start.replace(year=start.year + 1).isoformat())
    cap = json.dumps(raw | window | dict(automatic="monthly-step-down-cash-reduce-after-expiry.v1",
                                         combined_max_loss="90"))
    data = _document(LIMITS | window | dict(cap_record_digest=parse_pilot_cap_record(cap).digest,
                                           books=["full", "simplified"]))
    data["lower_limits"] = data | dict(current_step=2, risk_tier="CAPITAL_PRESERVATION", lambda_ref=.35)
    return cap, config(cap=cap, data=data, now=start).limits


def _fund(day, key, value, code=None, currency="USD"):
    kind = code or ("DEP" if value > 0 else "WITH")
    return (f'<StatementOfFundsLine accountId="{ACCOUNT}" date="{day:%Y%m%d}" activityCode="{kind}" '
            f'amount="{value}" currency="{currency}" transactionID="{key}"/>')


def _statement(start, end, rows):
    return fromstring(f'<FlexStatement fromDate="{start:%Y%m%d}" toDate="{end:%Y%m%d}">'
                      f'<StmtFunds>{rows}</StmtFunds></FlexStatement>')


def test_native_overlap_reversal_and_incomplete_windows():
    old = replace(PRIOR, ledger=dict(flow="0", entries={}))
    dep = _fund(DAY, "a", 20)
    reversal = _fund(DAY, "b", -20).replace("/>", ' reversalOf="a"/>')
    today = _statement(DAY, DAY, dep * 2 + reversal + _fund(DAY, "c", 40, currency="EUR"))
    proof = booked(today, old, DAY)
    assert proof["flow"] == "0" and len(proof["entries"]) == 2
    next_day = DAY + timedelta(days=1)
    old = replace(old, ledger=proof, flex_through=DAY, trade_date=next_day)
    assert booked(_statement(DAY, next_day, dep), old, next_day)["flow"] == "20"
    assert booked(_statement(DAY, next_day, _fund(DAY, "a", 15)), old, next_day)["flow"] == "15"
    for bad in (_statement(DAY, next_day, dep + _fund(DAY, "a", 10)),
                _statement(next_day + timedelta(days=1), next_day + timedelta(days=1), "")):
        with pytest.raises(ValueError):
            booked(bad, old, next_day)
    fx = _fund(next_day, "d", 30, "FX")
    assert booked(_statement(DAY, next_day, dep + reversal + fx), old, next_day)["flow"] == "30"


def test_book_after_transfer_frozen_choice_and_debt_sale():
    _, terms = _approval()
    book = _book(held=10)
    exposure = replace(book.risk.exposure, holdings={"SHY": D(3), "DBMF": D(10)})
    book = replace(book, risk=replace(book.risk, exposure=exposure), cash_usd=D(-22))
    book = sized(book, terms, dict(held_cash="100"))
    assert book.sizing_nav == 900
    sale, = mandatory(book, terms, dict(ended=False), None).orders
    assert (sale.side, sale.symbol, sale.quantity) == ("sell", "SHY", 2)
    assert mandatory(book, terms, dict(ended=True), None).orders[0].side == "sell"
    full = {"SHY": D(".25"), "QLD": D(".75")}
    simple = {"SHY": 1}
    targets, eligible, proof = select_book(full, simple, book, terms, False, None)
    assert eligible and targets["DBMF"] == D(".10")
    assert proof["choice"] == "full" and set(proof["scores"]) == {"full", "simplified"}
    changed = replace(book, sizing_nav=D(10))
    _, eligible, again = select_book(full, simple, changed, terms, False, proof)
    assert eligible and again == proof  # a price move after the choice does not stop the month
    _, eligible, small = select_book(full, simple, changed, terms, False, None)
    assert eligible and small["choice"] == "simplified" and D(small["scores"]["full"]) > 30


def _sample(base, now, nav, start, pnl, flow):
    return replace(base, account=replace(base.account, observed_at=now, realized_pnl=D(pnl)),
                   loss=replace(base.loss, observed_at=now, nav_usd=nav, first_day=False,
                                day_start_nav_usd=start, realized_pnl_since_start=D(pnl), pilot_net_flow_usd=flow),
                   exposure=replace(base.exposure, observed_at=now, trade_date=now.date(), nav_usd=nav))


def _roll(guard, base, now, nav, pnl, flow):
    previous = guard.read_state()
    proof = PilotRecovery(previous.approval_id, previous.trade_date, previous.watermark,
                          previous_close_nav_usd=nav, daily_loss_recovery=guard._limits.daily_loss_recovery,
                          day_opened_on=now.date(), day_opened_at=now - timedelta(minutes=15))
    return guard.recover(facts=_sample(base, now, nav, nav, pnl, flow), recovery=proof).state


def _grid_check(prior, decision, session, month):
    expected = prior.scaling.state.lambda_index
    if session == 3:
        valid = [i for i in range(1, 21) if SPEC.lambda_curve.envelope(i) <= decision.state.dd_act]
        expected = min(expected, max(valid)) if month == 5 else max(valid)
    assert decision.state.lambda_index == expected


def _calendar():
    # Four synthetic trading sessions per month. The intervening days are closed.
    rng = random.Random(94)
    for month in range(24):
        for session in range(4):
            i = NOW.month - 1 + month
            yield month, session, NOW.replace(year=NOW.year + i // 12, month=i % 12 + 1, day=8 + session * 4 + rng.randint(0, 2))


def _events(month, session, rng, day):
    credit = rng.randint(10, 24)
    debit = -rng.randint(49, 54) if month in (0, 3) else -rng.randint(4, 9)
    if session == 0:
        return credit, _fund(day, "dep", credit)
    if session == 1:
        return debit, _fund(day, "with", debit) + _fund(day, "eur", 20, currency="EUR")
    if session == 2:
        return 5, _fund(day, "fx", 5, "FX")
    return 0, ""


def _bridge(old, now, rows, sells):
    day = old.trade_date
    start = old.flex_through + timedelta(days=1)
    statement = _statement(start, day, rows)
    entries = statement.find("StmtFunds")
    for row in entries:
        row.set("transactionID", day.isoformat() + row.get("transactionID"))
    ledger = booked(statement, old, day)
    m = SimpleNamespace(report=report())
    fills = [PilotFill("QLD", -1, D(19))] if sells else []
    positions, cash = movements(m, old, old.observed_at + timedelta(hours=3), fills, ledger)
    return decode(encode(replace(old, ledger=ledger, trade_date=now.date(), flex_through=day,
                                 observed_at=now, positions=positions, cash_usd=cash)))


@pytest.mark.parametrize("renew", [False, True])
def test_two_unattended_years(tmp_path, renew):
    rng = random.Random(381)
    raw, limits = _approval()
    now = NOW
    guard = make_guard(tmp_path, lambda: now)
    guard._limits, guard._load_record, guard._gap = limits, lambda: raw, timedelta(days=40)
    base = collect(FakeIB()).risk
    guard.initialize(approval_id=limits.approval_id, facts=base)
    signal = initial_signal()
    old = replace(PRIOR, ledger=dict(flow="0", entries={}), cash_usd=D(4), positions={"QLD": 20})
    nav, cash, flow, pnl, index, peak = D(1000), D(4), D(0), D(0), D(1), D(1)
    days = list(_calendar())
    changes = {(1, 2): 5, (1, 3): -5, (2, 1): -20, (5, 1): -15, (5, 2): -15}
    changes.update({(19, i): -10 for i in range(4)})
    sales = {(m, 0) for m in rng.sample(range(12), 6)}
    steps, negative = [], []
    high = nav
    shares = 20
    for (month, session, _), (_, _, now) in zip(days, days[1:], strict=False):
        if renew and month == 11 and session == 3:
            prior = raw
            raw, guard._limits = _approval(now, limits.cap_record.digest)
            guard.renew_cap(predecessor_json=prior)
        value, rows = _events(month, session, rng, old.trade_date)
        sell = (month, session) in sales
        old = _bridge(old, now, rows, sell)
        cash += value + (19 if sell else 0)
        shares -= int(sell)
        assert old.positions == {"QLD": shares}
        negative.append(cash < 0)
        flow += value
        delta = changes.get((month, session), 0)
        pnl += delta
        index *= 1 + D(delta) / nav
        peak = max(index, peak)
        nav += value + delta
        high = max(high, nav, nav - value)
        if delta:
            next_open = now
            now = stamp = now.replace(year=old.flex_through.year, month=old.flex_through.month, day=old.flex_through.day) + timedelta(hours=1)
            sample = _sample(base, stamp, nav - value, nav - value - delta, pnl, flow - value)
            sample = replace(sample, exposure=replace(sample.exposure, trade_date=old.flex_through))
            state = guard.observe_pilot_risk(facts=sample).state
            assert bool(state.daily_latched_at) == (month == 2)
            now = next_open
        state = _roll(guard, base, now, nav, pnl, flow)
        assert state.trade_date == now.date() and not state.daily_latched_at
        if month == 5 and session == 3:
            state = guard.monthly_open(day=now.date(), prior_session=old.flex_through,
                                       opened=now - timedelta(minutes=15), cutoff=now + timedelta(hours=1))
        terms = guard.active_limits(state)
        steps.append(state.history["step"])
        assert old.flow == flow and old.cash_usd == cash and nav - 1000 - flow == pnl
        assert abs(D(state.history["index"]) - index) < D("1e-24")
        assert abs(D(state.history["peak"]) - peak) < D("1e-24")
        assert state.history["ended"] == (pnl <= -90)
        assert permits(terms, now, reduction=True)
        assert permits(terms, now, reduction=False) == (renew or now < limits.cap_record.valid_until)
        old = replace(old, day_start_nav_usd=nav)
        hwm, d, funds = _scheduled(signal, old, state.history, terms, SPEC, session == 3)
        assert hwm.twr_index == pytest.approx(float(index)) and d.nav_s == 1000 + flow
        assert hwm.governed_hwm_usd == high
        assert hwm.bankroll_twr_peak_index == pytest.approx(float(peak))
        _grid_check(signal, d, session, month)
        scaling = PilotScalingState(d.state, d.action, d.nav_s, d.dd_eff_current, d.drawdown, d.within_budget)
        signal = replace(signal, scaling=scaling, hwm=hwm, risk_tier=terms.risk_tier, funds=funds)
    assert any(negative) and steps == [1] * 23 + [2] * 72


def test_replay_disputed_credit_and_notices(tmp_path):
    from interactive_brokers_platform.application.v2_pilot_bound_guard import _replay, _notices

    raw, limits = _approval()
    guard = make_guard(tmp_path, lambda: NOW)
    guard._limits, guard._load_record = limits, lambda: raw
    guard.initialize(approval_id=limits.approval_id, facts=collect(FakeIB()).risk)
    state = guard.read_state()
    old = replace(PRIOR, ledger=dict(flow="0", entries={}))
    ledger = booked(_statement(DAY, DAY, _fund(DAY, "dep", 100)), old, DAY)
    raw = dict(NetLiquidation="1050", RealizedPnL="-50", UnrealizedPnL="0")
    sample = dict(values=raw, day=DAY.isoformat())
    state.history["disputed"] = [sample]
    from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected

    with pytest.raises(PilotCapRejected):
        _replay(state, limits, (old, old), NOW)
    replayed = _replay(state, limits, (old, replace(old, ledger=ledger)), NOW)
    assert replayed.max_loss_latched_at and "disputed" not in replayed.history
    h = replayed.history
    for amount in (1001, 1001, 1000, 1020):
        _notices(h, dict(NetLiquidation=str(amount), foreign="1", outside="1"), limits)
    assert h["notices"]["excess"]["count"] == 2
    assert h["notices"]["foreign"]["count"] == h["notices"]["outside"]["count"] == 1


def test_missing_activity_requests_contiguous_windows():
    from interactive_brokers_platform.application.v2_pilot_measurement import _windows

    old = replace(PRIOR, ledger=dict(flow="0", entries={}))
    sessions = {DAY + timedelta(days=i): None for i in range(67)}
    calls = []

    def read(start, end):
        calls.append((start, end))
        page = report(end=end.replace("-", ""))
        return replace(page, content=page.content.replace(b"20261206", start.replace("-", "").encode()))

    ledger = dict(period={"from": (DAY + timedelta(days=62)).isoformat(),
                          "to": (DAY + timedelta(days=65)).isoformat()})
    windows = _windows(SimpleNamespace(read_flex=read), old, ledger, sessions)
    assert len(windows) == 2 and calls[0][0] == DAY.isoformat()
    assert calls[1][0] == (DAY + timedelta(days=31)).isoformat()
    assert windows[1][0] == DAY + timedelta(days=61)


def test_signed_fallback_or_skip_and_permanent_sleeve_exit():
    from quant_platform_kit.common._pilot_schedule import trend

    _, terms = _approval()
    book = sized(_book(held=10, price=150), terms, None)
    simple = {"QLD": D(".9"), "SHY": D(".1")}
    full = {"SHY": D(".7"), "QLD": D(".3")}
    _, _, proof = select_book(full, simple, book, terms, False, None)
    assert proof["choice"] == "full" and D(proof["scores"]["full"]) == 20  # 10% idle cash is acceptable
    book = replace(book, sizing_nav=D(250))
    for allowed, choice in [(terms.books, "simplified"), ({"full"}, "skip")]:
        _, eligible, proof = select_book(full, simple, book, replace(terms, books=allowed), False, None)
        assert proof["choice"] == choice and eligible == (choice != "skip")
    @dataclass
    class State:
        trade_date: object
        history: dict

    state = State(book.risk.exposure.trade_date, {"step": 1})
    for price in (100, 75, 125):
        facts = _book(held=1, price=price).risk
        state = trend(state, facts, terms)
    assert state.history["trend_ended"]
    sale = mandatory(_book(held=1), terms, dict(state.history, ended=False), None)
    assert sale.mandatory and sale.orders and all(o.symbol == "DBMF" and o.side == "sell" for o in sale.orders)


def test_scoped_usd_book_ignores_foreign_cash():
    from interactive_brokers_platform.application.v2_pilot_facts import _usd_values

    rows = list(FakeIB().values.values())
    for tag, currency, value in [("CashBalance", "EUR", "250"), ("CashBalance", "USD", "-10"),
                                 ("NetLiquidationByCurrency", "USD", "750")]:
        rows.append(SimpleNamespace(account=ACCOUNT, modelCode="", currency=currency, tag=tag, value=value))
    values, stable = _usd_values(rows, ACCOUNT, NOW, True)
    assert stable and values["TotalCashValue"] == -10 and values["NetLiquidation"] == 750
    assert values["foreign"] == 1


def test_successor_must_name_drained_predecessor_and_same_root(monkeypatch):
    from interactive_brokers_platform.application import v2_pilot_baseline as baselines

    previous, current = dict(release="first"), dict(release="second")
    saved = baselines.BaselineState(replace(PRIOR, ledger=dict(writer=previous, retired=[], flow="75")),
                                    "a" * 64, timedelta(minutes=10))
    proof = dict(schema_version="pilot-successor.v1", registration_sha256=saved.registration_sha256,
                 predecessor=previous, successor=current, drained=True, journal="journal", baseline="base",
                 capital="cap", signal="signal", account_key="test")
    runtime = SimpleNamespace(binding=SimpleNamespace(account_key="test"), read_document=lambda _: json.dumps(proof),
                              namespace=SimpleNamespace(execution_marker="journal", baseline_state="base",
                                                        capital_state="cap", signal_state="signal"))
    guard = SimpleNamespace(_limits=None)
    monkeypatch.setattr(baselines, "writer", lambda *_: current)
    monkeypatch.setattr(baselines, "save", lambda uri, state, version, guard: version + 1)
    for key, bad in [("drained", False), ("account_key", "other"), ("journal", "other")]:
        with monkeypatch.context() as scoped:
            scoped.setitem(proof, key, bad)
            with pytest.raises(ValueError):
                baselines.continue_writer(runtime, saved, 1, guard)
    updated, version = baselines.continue_writer(runtime, saved, 1, guard)
    assert version == 2 and updated.baseline.flow == 75
    proof.update(predecessor=current, successor=previous)
    monkeypatch.setattr(baselines, "writer", lambda *_: previous)
    with pytest.raises(ValueError):
        baselines.continue_writer(runtime, updated, version, guard)


def test_conversion_confirmation_does_not_become_an_equity_fill():
    from interactive_brokers_platform.application.v2_pilot_flex import _parse
    from tests.test_v2_pilot_flex import _xml, START, END, ROW

    conversion = ROW.replace('assetCategory="STK"', 'assetCategory="CASH"').replace("QLD", "EUR.USD")
    page = replace(report(), content=_xml(conversion).encode())
    assert not _parse(page, ACCOUNT, START, END, automatic=True).rows
    with pytest.raises(ValueError):
        _parse(page, ACCOUNT, START, END)


def test_deployment_image_changes_writer_binding(monkeypatch):
    from interactive_brokers_platform.application.v2_pilot_assembly import build_pilot_runtime
    from interactive_brokers_platform.application.v2_pilot_baseline import writer
    from interactive_brokers_platform.application.v2_pilot_wiring_config import PilotWiringError, PREFIX
    from tests.pilot_live_support import Harness
    from tests.test_v2_pilot_observe import _wired, SECRETS
    from tests.test_v2_pilot_settle_only import RELEASE

    p = Harness(monkeypatch, paper=True, streaming=True)
    wiring, _ = _wired(p, readonly=False)
    _, limits = _approval()
    configured = wiring.load_config(p.runtime.now()).limits
    limits = replace(limits, fuse_source=configured.fuse_source, calendar_version=configured.calendar_version)
    monkeypatch.setattr(type(wiring), "load_config", lambda self, now: SimpleNamespace(limits=limits))
    env = dict(SECRETS)

    def load():
        return build_pilot_runtime(wiring, now=p.runtime.now, strategy_release=RELEASE, environ=env)

    with pytest.raises(PilotWiringError):
        load()
    env[PREFIX + "IMAGE_SHA256"] = "a" * 64
    before = writer(load(), limits)
    env[PREFIX + "IMAGE_SHA256"] = "b" * 64
    assert writer(load(), limits)["release"] != before["release"]


def test_two_independent_readings_settle_credit_without_spending_it(monkeypatch, prices):
    from tests.test_v2_pilot_trend import _pilot, _run, _tick
    from quant_platform_kit.common.pilot_reservations import _parse
    from tests.pilot_live_support import GcsPilotCapStateStore

    p = _pilot(monkeypatch, prices, automatic=True)
    _tick(p, 60)
    for tag in ("NetLiquidation", "SettledCash", "TotalCashValue"):
        p.ib.values[tag].value = "2100"
    assert _run(p).status == "blocked" and not p.ib.writes
    _tick(p, 60)
    result = _run(p)
    h = _parse(GcsPilotCapStateStore(p.ns.capital_state).load()[0]).history
    assert "disputed" not in h and D(h["confirmed"]) == 100
    assert result.evidence.submitted, result.reasons


def test_orphan_smoke_claim_needs_close_before_next_number(monkeypatch, prices):
    from tests.test_v2_pilot_trend import _pilot, _run, _tick, _roll
    from interactive_brokers_platform.application import v2_pilot_live_factory as factory
    from quant_platform_kit.common.session_guarded_execution_port import SessionGuardRejected

    p = _pilot(monkeypatch, prices, automatic=True)
    _tick(p, 60)
    create = factory.claim_smoke

    def crash(*args):
        create(*args)
        raise SessionGuardRejected("PILOT_SMOKE_REVIEW")

    with monkeypatch.context() as patch:
        patch.setattr(factory, "claim_smoke", crash)
        assert _run(p).status == "blocked" and not p.ib.writes
    _tick(p, 60)
    _run(p)
    assert not p.ib.writes
    _roll(p, NOW.replace(year=2027, month=1, day=4), pnl=0)
    _tick(p, 60)
    receipt = _run(p)
    assert receipt.evidence.smoke and len(p.ib.writes) == 1, receipt.reasons


def test_delayed_observation_still_ends_before_next_month(monkeypatch, prices):
    from tests.test_v2_pilot_trend import _pilot, _run, _tick, _roll
    from interactive_brokers_platform.application import v2_pilot_live_factory as factory
    from quant_platform_kit.common.pilot_reservations import _parse
    from tests.pilot_live_support import GcsPilotCapStateStore

    p = _pilot(monkeypatch, prices, automatic=True)
    _tick(p, 60)
    p.ib.values["NetLiquidation"].value = "1900"
    p.ib.values["UnrealizedPnL"].value = "-100"
    load = factory.load_signal

    def slow(*args):
        p.ib.now += timedelta(seconds=31)
        return load(*args)

    with monkeypatch.context() as patch:
        patch.setattr(factory, "load_signal", slow)
        assert _run(p).status == "blocked"
    p.ib.values["NetLiquidation"].value = "2000"
    p.ib.values["UnrealizedPnL"].value = "0"
    _roll(p, NOW.replace(year=2027, month=1, day=4), pnl=0)
    assert _parse(GcsPilotCapStateStore(p.ns.capital_state).load()[0]).history["ended"]
    _tick(p, 60)
    _run(p)
    assert not p.ib.writes


def _window(old, rows, cash, nav, *, fx="", gap=0):
    from interactive_brokers_platform.application.v2_pilot_flows import candidates

    _, limits = _approval()
    through = old.trade_date + timedelta(days=gap)
    statement = _statement(old.trade_date, through, rows)
    equity = (f'<EquitySummaryInBase><EquitySummaryByReportDateInBase reportDate="{through:%Y%m%d}" '
              f'total="{nav}"/></EquitySummaryInBase>')
    statement.append(fromstring(equity))
    if fx:
        statement.append(fromstring(fx))
    ledger = dict(external_flow_facts=dict(status="available"), executions=dict(status="available", records=[]))
    sessions = {old.trade_date + timedelta(days=i): (old.observed_at + timedelta(days=i),
                old.observed_at + timedelta(days=i, hours=5)) for i in range(gap + 2)}
    measurement = SimpleNamespace(ledger=ledger, report=report(), sessions=sessions, through=through,
                                  confirmed=None, now=old.observed_at + timedelta(days=gap + 1))
    return candidates(measurement, statement, old, limits, {through: D(nav)}, {}, D(0), D(cash), None)


def test_opening_credit_gap_and_conversion_without_usd_row():
    old = replace(PRIOR, ledger=dict(flow="0", entries={}))
    captured, = _window(old, _fund(DAY, "opening", 100), 1000, 1000)
    assert captured.flow == 0 and captured.ledger["captured"] == ["opening"]
    gap = _window(captured, "", 1000, 990, gap=2)
    assert len(gap) == 3 and gap[-1].day_start_nav_usd == 990
    fx = (f'<CashReport><CashReportCurrency accountId="{ACCOUNT}" currency="EUR" '
          'startingCash="50" endingCash="10"/></CashReport>')
    converted, = _window(gap[-1], "", 1043, 1033, fx=fx)
    assert converted.flow == 43 and converted.realized_offset_usd == -10


def test_revised_entry_replays_closes_without_reset(tmp_path):
    from interactive_brokers_platform.application.v2_pilot_bound_guard import _revised
    from interactive_brokers_platform.application.v2_pilot_flows import _closes

    raw, limits = _approval()
    guard = make_guard(tmp_path, lambda: NOW)
    guard._limits, guard._load_record = limits, lambda: raw
    guard.initialize(approval_id=limits.approval_id, facts=collect(FakeIB()).risk)
    old = replace(PRIOR, ledger=dict(flow="0", entries={}))
    prior, = _window(old, _fund(DAY, "credit", 50), 1050, 1060)
    for value in (20, 0):
        row = _fund(DAY, "credit", value) if value else ""
        ledger = booked(_statement(DAY, prior.trade_date, row), prior, prior.trade_date)
        _closes(ledger, prior, prior.trade_date, 1010 + value, [])
        candidate = replace(prior, ledger=ledger)
        state = _revised(guard.read_state(), limits, prior, candidate, NOW)
        assert D(state.history["index"]) == D("1.01")
        assert D(state.history["flow"]) == value and state.day_start_nav_usd == 1010 + value


@pytest.mark.parametrize("fresh, ended", [(1000, False), (900, True)])
def test_unsettled_period_uses_three_sessions_and_fresh_evidence(tmp_path, fresh, ended):
    from interactive_brokers_platform.application.v2_pilot_bound_guard import _replay

    raw, limits = _approval()
    guard = make_guard(tmp_path, lambda: NOW)
    guard._limits, guard._load_record = limits, lambda: raw
    guard.initialize(approval_id=limits.approval_id, facts=collect(FakeIB()).risk)
    state = guard.read_state()
    sample = dict(NetLiquidation="900", RealizedPnL="0", UnrealizedPnL="0")
    state.history["disputed"] = [dict(day=DAY.isoformat(), values=sample, at=NOW.isoformat())]
    old = replace(PRIOR, ledger=dict(flow="0", entries={}))
    for n in range(3):
        state = _replay(state, limits, (old, old, D(fresh), D(0)), NOW + timedelta(days=n + 1))
        assert bool(state.history.get("disputed")) == (n < 2)
        assert state.history["ended"] == (ended and n == 2)
        old = replace(old, trade_date=old.trade_date + timedelta(days=1))
    if ended:
        assert state.max_loss_latched_at == NOW


def test_failed_account_download_recovers_on_broker_evidence(monkeypatch, prices):
    from tests.test_v2_pilot_trend import _pilot, _run, _tick
    from interactive_brokers_platform.application import v2_pilot_facts as facts

    p = _pilot(monkeypatch, prices, automatic=True)
    _tick(p, 60)

    def interrupted(*args, **kwargs):
        raise TimeoutError

    with monkeypatch.context() as patch:
        patch.setattr(facts, "_settled_cash_for_currency", interrupted)
        assert _run(p).status == "blocked" and not p.ib.writes
    _tick(p, 60)
    receipt = _run(p)
    assert receipt.evidence.smoke and len(p.ib.writes) == 1, receipt.reasons
