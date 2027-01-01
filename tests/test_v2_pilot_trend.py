"""Synthetic protected approvals, SHY-funded targets and the monthly PAPER path."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from hashlib import sha256
import json

from ib_insync import Position
import pytest
from quant_platform_kit.common.jsonio import canonical_json_bytes
from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError, substitution_digest
from quant_platform_kit.risk.pilot_live_cap import parse_pilot_cap_record

from interactive_brokers_platform.application import v2_pilot_signal_inputs as history
from interactive_brokers_platform.application import v2_pilot_signal_state as states
from interactive_brokers_platform.application.v2_pilot_baseline import encode, load
from interactive_brokers_platform.application.v2_pilot_plan import V2Weights, _transfer, build_pilot_planner
from interactive_brokers_platform.application.v2_pilot_registration import capture, register
from interactive_brokers_platform.application.v2_pilot_signals import PilotSignals, checkpoint_weights
from interactive_brokers_platform.application.v2_pilot_wiring_config import REGISTRATION
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests import pilot_live_support as support
from tests import test_v2_pilot_day_roll as roll
from tests import test_v2_pilot_initial_build as initial
from tests import test_v2_pilot_month_start as month
from tests.test_v2_pilot_config import LIMITS, NOW, TABLE, config
from tests.test_v2_pilot_facts import DAY, fill, report
from tests.test_v2_pilot_initial_build import prices as prices  # noqa: F401
from tests.test_v2_pilot_per_call import _configure
from tests.test_v2_pilot_plan import SCALING, _snapshot
from tests.test_v2_pilot_requote import _tick
from tests.test_v2_pilot_signals import SIGNAL
from tests.test_v2_pilot_wiring import env, reason, wire

TREND = dict(symbol="DBMF", base_bps=1000, max_bps=1000, shy_floor_bps=1500)
TABLE9 = TABLE | {"DBMF": "DBMF"}


def _document(data=LIMITS, table=TABLE9):
    return data | dict(
        trend=TREND, allowed_symbols=list(table.values()), max_positions=9,
        substitution_table=table, substitution_digest=substitution_digest(table),
        execution_universe={s: dict(signal_symbol=t, con_id=i, primary_exchange="TEST")
                            for i, (t, s) in enumerate(table.items(), 1)},
        nominal_caps=dict.fromkeys(table.values(), 1),
        max_position_usd_by_symbol=dict.fromkeys(table.values(), data["initial_nav_usd"]),
        product_leverage_factors={s: 2 if s == "QLD" else 1 for s in table.values()},
        total_effective_exposure_cap=2,
    )


def _book(held=0, price=20):
    snapshot = _snapshot(holdings={"DBMF": D(held)} if held else {})
    exposure = snapshot.risk.exposure
    quote = replace(exposure.quotes["SHY"], symbol="DBMF", ask=D(price), bid=D(price) - D(".01"))
    exposure = replace(exposure, quotes=dict(exposure.quotes) | {"DBMF": quote})
    return replace(snapshot, risk=replace(snapshot.risk, exposure=exposure))


def _plan(core, *, full=None, fallback=False, off=False, book=None, limits=None):
    inputs = V2Weights(core if full is None else full, core, True, (), used_simplified_fallback=fallback)
    return build_pilot_planner(lambda *_: inputs, trend_off=off)(
        DAY, book or _book(), limits or config(data=_document()).limits, SCALING,
    )


def test_every_shy_basis_point():
    for bps in range(10001):
        shy = D(bps) / 10000
        original = {"SHY": shy, "SCHD": 1 - shy}
        reference, result, debit = _transfer(original, original, False, D(".15"))
        assert debit == D(min(1000, max(0, bps - 1500))) / 10000
        assert result == reference and result.get("DBMF", 0) == debit
        assert result["SHY"] == shy - debit >= min(shy, D(".15"))
        assert sum(result.values()) == 1 and result["SCHD"] == 1 - shy
        assert original == {"SHY": shy, "SCHD": 1 - shy}


@pytest.mark.parametrize("qqq", ["QNDX", "QQQM"])
def test_independent_reference_rounding_and_subshare(qqq):
    table = TABLE9 | {"QQQ": qqq}
    limits = config(data=_document(table=table)).limits
    plan = _plan({"SHY": .22}, full={"SHY": .35, "QQQ": .5}, limits=limits, book=_book(price=200))
    assert plan.targets == {"SHY": D(".15"), "DBMF": D(".07")}
    assert plan.frozen_targets == {"SHY": D(".28"), "DBMF": D(".07"), qqq: D(".5")}
    assert plan.orders and all(o.symbol == "SHY" for o in plan.orders)
    core = {"SHY": .35, "SCHD": .35, "GLD": .3000000000000001}
    plan = _plan(core, limits=limits)
    assert plan.is_valid and sum(plan.targets.values()) == 1
    assert plan.targets["SHY"] == D(".2499999999999999") and plan.targets["DBMF"] == D(".10")
    assert _plan({"SCHD": .3}).targets == {"SCHD": D(".3")}


@pytest.mark.parametrize("fallback", [True, False])
def test_core_injection_excess_and_caps(fallback):
    core = {"SHY": .35}
    for bad in ({"DBMF": 0}, {"DBMF": .16}):
        with pytest.raises(PilotLimitError):
            _plan(core, full=bad, fallback=fallback)
        with pytest.raises(PilotLimitError):
            _plan(bad, full=core, fallback=fallback, off=True)
    assert not _plan({"SHY": 1.00000000001}, fallback=fallback).is_valid
    limits = config(data=_document()).limits
    for change in (dict(nominal_caps=dict(limits.nominal_caps) | {"DBMF": D(".09")}),
                   dict(total_effective_exposure_cap=D(".4"),
                        product_leverage_factors=dict(limits.product_leverage_factors) | {"DBMF": 2})):
        plan = _plan(core, fallback=fallback, limits=replace(limits, **change))
        assert not plan.is_valid and not plan.orders
    if fallback:
        cap = replace(limits, nominal_caps=dict(limits.nominal_caps) | {"SHY": D(".3")})
        assert not _plan(core, fallback=True, limits=cap).is_valid
    else:
        assert not _plan(core | {"SCHD": .2}, full=core | {"SCHD": .1}).is_valid
        assert _plan(core, full={"SHY": .24}).targets["DBMF"] == D(".09")


def test_switch_only_reduces_and_mode_binding_still_applies():
    with pytest.raises(PilotLimitError):
        config(data=_document(), mode="live")
    assert reason(env(TREND_OFF="yes")) == "malformed"
    assert not wire().deployment.trend_off
    provider = wire(env(TREND_OFF="true", REGISTRATION_SHA256="c" * 64)).signals(lambda: NOW)
    assert provider.trend_off
    for off in (True, False):
        with pytest.raises(PilotLimitError):
            _plan({"SHY": .35}, book=_snapshot(holdings={"DBMF": D(2)}), off=off)
        with pytest.raises(PilotLimitError):
            _plan({"SHY": .35}, limits=replace(config(data=_document()).limits, trend=None), off=off)
    plan = _plan({"SHY": .35}, off=True, book=_book(held=5))
    assert plan.targets == {"SHY": D(".35")}
    assert [(o.symbol, o.side, o.quantity) for o in plan.orders][:1] == [("DBMF", "sell", 5)]
    limits = replace(config(data=_document()).limits, no_trade_band_bps=D(201))
    assert any(o.symbol == "DBMF" for o in _plan({"SHY": .35}, off=True, book=_book(held=1), limits=limits).orders)


@pytest.mark.parametrize("tier,exposure", [
    ("CAPITAL_PRESERVATION", .35), ("BALANCED_COMPOUNDING", .65), ("GROWTH_COMPOUNDING", 1.),
])
def test_legacy_registration_bytes_and_core_intent(monkeypatch, tier, exposure):
    from quant_platform_kit.common.pilot_reservations import _execution_limits, _parse

    monkeypatch.setattr(support, "LIMITS", dict(LIMITS, risk_tier=tier, lambda_ref=exposure))
    p = support.Harness(monkeypatch, paper=True)
    initial_signal = support.initial_signal()
    text = capture(p.runtime, initial_signal)
    p.docs[REGISTRATION] = text
    p.runtime = replace(p.runtime, registration_sha256=sha256(text.encode()).hexdigest())
    assert register(p.runtime).status == "completed"
    limits = p.runtime.approved().limits
    raw, _ = support.GcsPilotCapStateStore(p.ns.capital_state).load()
    saved = _parse(raw)
    assert saved._dump() == raw and saved.execution_limits == _execution_limits(limits)
    assert saved.execution_limits["risk_tier"] == tier and "risk_tiers" not in saved.execution_limits
    assert states.load_signal(p.ns.signal_state, p.runtime.registration_sha256, tier) == (initial_signal, 1)
    assert states.scaling_decision(initial_signal.scaling).lambda_eff == exposure
    baseline = load(p.ns.baseline_state)[0].baseline
    assert text.encode() == canonical_json_bytes(dict(
        schema_version=REGISTRATION, initial_signal=initial_signal.encode(), account_type="cash",
        approval_id=p.runtime.approval_id, max_observation_gap_seconds=120,
        measured_nav_usd="1000", **encode(baseline),
    ))
    weights = {"QLD": .1}
    assert _plan(weights, limits=config().limits, off=True) == _plan(weights, limits=config().limits)
    assert _plan(weights, limits=limits) == _plan(weights, limits=config().limits)


def test_unknown_signal_tier():
    with pytest.raises(ValueError):
        states.SignalState.decode(dict(support.initial_signal().encode(), risk_tier="LOSS_LIMIT_33"))


def test_core_alone_selects_fallback(monkeypatch):
    month._history(monkeypatch)
    state = states.advance(support.initial_signal(SIGNAL, 1000), replace(
        support.PRIOR, trade_date=month.OPEN.date(), flex_through=SIGNAL,
    ), ending_equity_usd=1000)
    scaling = states.scaling_decision(state.scaling)
    limits = config(data=_document()).limits
    for cents, fallback in ((79.62, False), (79.63, True)):
        for price in (20, 500):
            snapshot = _book(price=price)
            exposure = snapshot.risk.exposure
            quotes = dict(exposure.quotes)
            for s, value in (month.PRICES | {"SPYM": cents}).items():
                quotes[s] = replace(quotes[s], ask=D(str(value)), bid=D(str(value)) - D(".01"))
            book = replace(snapshot, risk=replace(snapshot.risk, exposure=replace(
                exposure, quotes=quotes, nav_usd=D(1000),
            )))
            weights = checkpoint_weights(state, book, scaling, TABLE9)
            assert weights.used_simplified_fallback is fallback
            plan = build_pilot_planner(lambda *_: weights)(DAY, book, limits, scaling)
            assert plan.is_valid and plan.targets == plan.frozen_targets
            assert plan.targets["DBMF"] == D(".1")
            assert ("SPYM" not in plan.targets) is fallback
            assert any(o.symbol == "DBMF" for o in plan.orders) is (price == 20)


def _pilot(monkeypatch, prices, *, automatic=False, expiry="2027-02-10T00:00:00Z", gap=420,
           approval=LIMITS, trend=TREND):
    prices["SPY"][initial.ANCHOR] = prices["SPY"][SIGNAL] = 110.
    prices["SPY"][date(2026, 12, 31)] = 80.
    start = NOW.replace(day=31)
    cap = json.loads(support.CAP) | dict(valid_until=expiry)
    cap["steps"][0]["max_capital"] = "2000"
    if automatic:
        cap["steps"].append(dict(step=2, max_capital="2000", max_loss="40"))
        cap.update(automatic="monthly-step-down-cash-reduce-after-expiry.v1", combined_max_loss="90")
    monkeypatch.setattr(support, "CAP", json.dumps(cap))
    limits = _document(approval | dict(
        initial_nav_usd="2000", valid_until=cap["valid_until"],
        cap_record_digest=parse_pilot_cap_record(support.CAP).digest,
        max_order_notional_usd="600", max_daily_turnover_usd="2000",
    ))
    limits["trend"] = trend
    if automatic:
        limits.update(books=["full", "simplified"])
        lower = "LOSS_LIMIT_15" if limits["risk_tier"].startswith("LOSS_LIMIT_") else "CAPITAL_PRESERVATION"
        limits["lower_limits"] = limits | dict(current_step=2, risk_tier=lower, lambda_ref=.35)
    monkeypatch.setattr(support, "LIMITS", limits)
    monkeypatch.setattr(support, "NOW", start)
    monkeypatch.setattr(support, "DAY", start.date())
    monkeypatch.setattr(support.TradingIB, "now", start)
    p = support.Harness(monkeypatch, paper=True)
    for tag in ("NetLiquidation", "TotalCashValue", "SettledCash"):
        p.ib.values[tag].value = "2000"
    p.runtime = replace(p.runtime, read_flex=lambda: report(end="20261230"),
                        max_observation_gap=timedelta(seconds=gap))
    _tick(p, 0)
    p.books = dict.fromkeys(TABLE9.values(), 20.)

    def read(symbol):
        ask = p.books[symbol]
        return replace(p.quote, symbol=symbol, bid=ask, ask=ask, trade_time=None, trade_price=None)

    monkeypatch.setattr(support.PilotRuntime, "open_quotes", lambda *_: nullcontext(read))
    state = states.fresh_start(start.date(), p.runtime.approved().limits)
    text = capture(p.runtime, state)
    data = json.loads(text)
    assert data["initial_signal"]["weights"] == state.weights and "DBMF" not in state.weights
    assert data["trend"] == trend and data["substitution_digest"] == substitution_digest(TABLE9)
    p.docs[REGISTRATION] = text
    p.runtime = replace(p.runtime, registration_sha256=sha256(text.encode()).hexdigest())
    assert register(p.runtime).status == "completed"
    # Use the normal order keys and synthetic broker IDs without seeding a second baseline.
    p.initialize = lambda: None
    _configure(p, {})
    return p


def _run(p, *, off=False):
    history.signal_inputs.cache_clear()
    provider = PilotSignals(p.ns.signal_state, p.runtime.registration_sha256, p.tier, TABLE9,
                            p.runtime.now, trend_off=off)
    p.runtime = replace(p.runtime, plan=provider.plan, build_scaling_reader=provider.build_scaling_reader)
    return run_pilot_rehearsal(signal_date=history.signal_date_for(p.ib.now.date()), runtime=p.runtime)


def _fill(p):
    ib = p.ib
    contract, order = ib.writes[-1]
    qty = order.totalQuantity if order.action == "BUY" else -order.totalQuantity
    row = fill(f"fill-{len(ib.writes)}", price=order.lmtPrice, side="BOT" if qty > 0 else "SLD", fee=0)
    row.contract = contract
    ex = row.execution
    ex.time, ex.shares, ex.clientId = ib.now, abs(qty), order.clientId
    ex.orderRef, ex.permId, ex.orderId = order.orderRef, order.permId, order.orderId
    ib.executions.append(row)
    held = {r.contract.symbol: r for r in ib.positions}
    previous = held.pop(contract.symbol, None)
    shares = qty + (previous.position if previous else 0)
    assert shares >= 0
    if shares:
        held[contract.symbol] = Position(order.account, contract, shares, order.lmtPrice)
    ib.positions = list(held.values())
    cash = D(ib.values["TotalCashValue"].value) - qty * D(str(order.lmtPrice))
    for tag in ("TotalCashValue", "SettledCash"):
        ib.values[tag].value = str(cash)


def _rebalance(p, *, off=False):
    for _ in range(18):
        _tick(p, 60)
        result = _run(p, off=off)
        assert result.status == "completed", result.reasons
        if not result.evidence.submitted:
            return {r.contract.symbol: r.position for r in p.ib.positions}
        assert result.evidence.smoke == (len(p.ib.writes) == 1)
        _fill(p)
    pytest.fail("rebalance did not converge")


def _roll(p, start, *, dividend=False, off=False, retain=False, flow=0, pnl=1):
    ib, account = p.ib, p.ns.account_id
    days = [d for d in history.sessions(start.date()) if ib.now.date() <= d < start.date()]
    end = days[-1].strftime("%Y%m%d")
    trades = ""
    for row in ib.executions:
        ex = row.execution
        qty = int(ex.shares) * (1 if ex.side == "BOT" else -1)
        trades += (f'<Trade accountId="{account}" levelOfDetail="EXECUTION" ibExecID="{ex.execId}" '
                   f'orderReference="{ex.orderRef}" ibOrderID="{ex.orderId}" '
                   f'tradeDate="{days[0]:%Y%m%d}" dateTime="{ex.time.astimezone(support._ET):%Y%m%d;%H%M%S}" quantity="{qty}" '
                   f'tradePrice="{ex.price}" buySell="{"BUY" if qty > 0 else "SELL"}" currency="USD" '
                   f'assetCategory="STK" symbol="{row.contract.symbol}" ibCommission="0" '
                   'ibCommissionCurrency="USD" taxes="0"/>')
    positions = "".join(
        f'<OpenPosition accountId="{account}" model="" assetCategory="STK" currency="USD" '
        f'symbol="{r.contract.symbol}" reportDate="{end}" position="{r.position}" '
        'fifoPnlUnrealized="0" levelOfDetail="SUMMARY"/>' for r in ib.positions)
    events = ""
    if dividend:
        for key in ("NetLiquidation", "TotalCashValue", "SettledCash"):
            ib.values[key].value = str(D(ib.values[key].value) + 1)
        events = "".join(
            f'<CashTransaction accountId="{account}" transactionID="{i}" currency="USD" symbol="DBMF" '
            f'type="{name}" amount="{amount}" dateTime="{end};130000"/>'
            for i, (name, amount) in enumerate((("Dividends", "1.25"), ("Withholding Tax", "-0.25")), 1))
    cash = ib.values["TotalCashValue"].value
    equity = "".join(
        f'<EquitySummaryByReportDateInBase accountId="{account}" currency="USD" '
        f'reportDate="{day:%Y%m%d}" total="{2000 + flow + pnl}"/>' for day in days)
    funds = '<StmtFunds status="Final"/>'
    if flow:
        kind = "WITH" if flow < 0 else "DEP"
        funds = (f'<StmtFunds status="Final"><StatementOfFundsLine accountId="{account}" currency="USD" '
                 f'activityCode="{kind}" transactionID="move" date="{end}" amount="{flow}"/></StmtFunds>')
    flex = report(end=end, funds=funds, events=f"""
        <CashTransactions status="Final">{events}</CashTransactions><CorporateActions status="Final"/>
        <Trades status="Final">{trades}</Trades><OpenPositions status="Final">{positions}</OpenPositions>
        <EquitySummaryInBase status="Final">{equity}</EquitySummaryInBase>
        <CashReport status="Final"><CashReportCurrency accountId="{account}" model="" currency="USD"
        fromDate="20261206" toDate="{end}" endingCash="{cash}" endingSettledCash="{cash}"/></CashReport>""")
    baseline = load(p.ns.baseline_state)[0].baseline
    first = baseline.flex_through + timedelta(days=1) if baseline.ledger else days[0]
    flex = replace(flex, content=flex.content.replace(b"20261206", first.strftime("%Y%m%d").encode()))
    if not retain:
        ib.executions = []
    roll._next(p, flex, start=start)
    result = _run(p, off=off)
    assert result.status == "completed" and result.evidence.close_proofs, result.reasons
    assert result.evidence.reconciliation.cash == "matched"
    assert load(p.ns.baseline_state)[0].baseline.realized_offset_usd == pnl


def test_registration_initial_build_restart_and_off(monkeypatch, prices):
    p = _pilot(monkeypatch, prices)
    _tick(p, 60)
    first = _run(p)
    assert first.status == "completed" and first.evidence.smoke, first.reasons
    [(contract, order)] = p.ib.writes
    assert (contract.symbol, order.action, order.totalQuantity) == ("DBMF", "BUY", 1)
    _run(p)
    assert len(p.ib.writes) == 1
    _fill(p)
    assert _rebalance(p)["DBMF"] == 10
    january = NOW.replace(year=2027, month=1, day=4)
    _roll(p, january, dividend=True)
    assert _rebalance(p)["DBMF"] == 10
    february = january.replace(month=2, day=1)
    for series in prices.values():
        series.update({day: 100. for day in history.sessions(february.date()) if day > january.date()})
    _roll(p, february, off=True)
    before = len(p.ib.writes)
    assert "DBMF" not in _rebalance(p)
    assert [(o.action, o.totalQuantity) for c, o in p.ib.writes[before:] if c.symbol == "DBMF"] == [("SELL", 10)]


def test_missing_ninth_book_blocks_execution(monkeypatch, prices):
    p = _pilot(monkeypatch, prices)
    del p.books["DBMF"]
    assert _run(p).status == "blocked" and not p.ib.writes


def test_automatic_registration_and_close(monkeypatch, prices):
    p = _pilot(monkeypatch, prices, automatic=True)
    _tick(p, 60)
    result = _run(p)
    assert result.status == "completed" and result.evidence.smoke, result.reasons
    saved = states.load_signal(p.ns.signal_state, p.runtime.registration_sha256, p.tier)[0]
    assert saved.book["choice"] in ("full", "simplified")
    _fill(p)
    _roll(p, NOW.replace(year=2027, month=1, day=4), dividend=True, retain=True)
    assert load(p.ns.baseline_state)[0].baseline.ledger["flow"] == "0"


def _manual(p, symbol, qty, execution):
    from ib_insync import Stock

    ib = p.ib
    contract = Stock(symbol, "SMART", "USD")
    row = fill(execution, price=20, side="BOT" if qty > 0 else "SLD", fee=0)
    row.contract = contract
    ex = row.execution
    ex.time, ex.shares, ex.orderRef = ib.now, abs(qty), ""
    ex.orderId = 100 + len(ib.executions)
    ib.executions.append(row)
    held = {r.contract.symbol: r for r in ib.positions}
    shares = qty + (held[symbol].position if symbol in held else 0)
    held[symbol] = Position(p.ns.account_id, contract, shares, 20)
    ib.positions = list(held.values())
    for tag in ("TotalCashValue", "SettledCash"):
        ib.values[tag].value = str(D(ib.values[tag].value) - qty * 20)


def test_unannounced_withdrawal_and_owner_sale(monkeypatch, prices):
    from quant_platform_kit.common.pilot_reservations import _parse

    p = _pilot(monkeypatch, prices, automatic=True)
    _tick(p, 60)
    _manual(p, "SHY", 99, "manual-a")
    _manual(p, "SHY", -1, "manual-b")
    _manual(p, "EXTRA", 1, "manual-c")
    for tag in ("TotalCashValue", "SettledCash", "NetLiquidation"):
        p.ib.values[tag].value = str(D(p.ib.values[tag].value) - 60)
    _tick(p, 60)
    result = _run(p)
    assert result.status == "blocked" and not p.ib.writes
    before = _parse(support.GcsPilotCapStateStore(p.ns.capital_state).load()[0])
    assert not before.max_loss_latched_at and before.history["disputed"]
    _roll(p, NOW.replace(year=2027, month=1, day=4), retain=True, flow=-60, pnl=0)
    old = load(p.ns.baseline_state)[0].baseline
    assert old.flow == -60 and old.cash_usd == -40 and old.positions == {"SHY": 98, "EXTRA": 1}
    state = _parse(support.GcsPilotCapStateStore(p.ns.capital_state).load()[0])
    assert not state.max_loss_latched_at and D(state.history["index"]) == 1
    assert state.history["notices"]["outside"]["count"] == 1 and "disputed" not in state.history
    p.ib.executions = []
    _tick(p, 60)
    result = _run(p)
    assert result.status == "completed" and result.evidence.submitted, result.reasons
    contract, order = p.ib.writes[-1]
    assert (contract.symbol, order.action, order.totalQuantity) == ("SHY", "SELL", 3)


def test_unbooked_credit_cannot_mask_loss_and_end_reduces(monkeypatch, prices):
    from quant_platform_kit.common.pilot_reservations import _parse

    p = _pilot(monkeypatch, prices, automatic=True)
    _tick(p, 60)
    _manual(p, "SHY", 80, "external")
    for tag in ("TotalCashValue", "SettledCash"):
        p.ib.values[tag].value = "500"
    p.ib.values["NetLiquidation"].value = "2050"
    p.ib.values["UnrealizedPnL"].value = "-50"
    _tick(p, 60)
    assert _run(p).status == "blocked" and not p.ib.writes
    store = support.GcsPilotCapStateStore(p.ns.capital_state)
    before = _parse(store.load()[0])
    assert before.daily_latched_at and before.max_loss_latched_at
    assert D(before.history["breach"]["pnl"]) == -50
    p.ib.values["UnrealizedPnL"].value = "0"
    _roll(p, NOW.replace(year=2027, month=1, day=4), retain=True, flow=100, pnl=-50)
    p.ib.executions = []
    after = _parse(store.load()[0])
    assert after.history["step"] == 2 and D(after.history["floor"]) == -90
    assert after.history["breach"] == before.history["breach"] and not after.max_loss_latched_at
    assert D(after.history["index"]) == D(".975")
    p.ib.values["NetLiquidation"].value = "2010"
    p.ib.values["UnrealizedPnL"].value = "-40"
    _tick(p, 60)
    p.fuse["reason"] = "LOSS_LOCK_REDUCE_ONLY"
    p.fuse["readback"].update(fuse_level="L1", fuse_latched=True, blocks_orders=True, blocks_eligibility=True)
    receipt = _run(p)
    assert _parse(store.load()[0]).history["ended"]
    assert receipt.status == "completed" and receipt.evidence.submitted, receipt.reasons
    [(contract, order)] = p.ib.writes
    assert contract.symbol == "SHY" and order.action == "SELL" and 0 < order.totalQuantity <= 30


@pytest.mark.parametrize("lag", [True, False])
def test_withdrawal_never_ends_pilot(monkeypatch, prices, lag):
    from quant_platform_kit.common.pilot_reservations import _parse

    p = _pilot(monkeypatch, prices, automatic=True)
    _tick(p, 60)
    p.ib.values["NetLiquidation"].value = "1900"
    if not lag:
        p.ib.values["TotalCashValue"].value = "1900"
        p.ib.values["UnrealizedPnL"].value = "NaN"
    assert _run(p).status == "blocked" and not p.ib.writes
    store = support.GcsPilotCapStateStore(p.ns.capital_state)
    assert not _parse(store.load()[0]).max_loss_latched_at
    p.ib.values["UnrealizedPnL"].value = "0"
    p.ib.values["TotalCashValue"].value = "1900"
    _roll(p, NOW.replace(year=2027, month=1, day=4), flow=-100, pnl=0)
    assert not _parse(store.load()[0]).max_loss_latched_at


def test_end_child_respects_turnover_left():
    from tests.test_v2_pilot_automatic import _approval
    from interactive_brokers_platform.application.v2_pilot_automatic import mandatory

    _, limits = _approval()
    limits = replace(limits, max_order_notional_usd=D(600), max_daily_turnover_usd=D(300))
    book = _book(held=25)
    exposure = replace(book.risk.exposure, filled_turnover_usd=D(100))
    snapshot = replace(book, risk=replace(book.risk, exposure=exposure))
    sale, = mandatory(snapshot, limits, dict(ended=True), None).orders
    assert sale.quantity == 10


def _after_binding(monkeypatch, action):
    from interactive_brokers_platform.application.v2_pilot_live_factory import _PilotCycle

    original = _PilotCycle._final

    def final(cycle, order):
        original(cycle, order)
        action()

    monkeypatch.setattr(_PilotCycle, "_final", final)


@pytest.mark.parametrize("source", ["signal", "quote"])
def test_expiry_during_last_read(monkeypatch, prices, source):
    p = _pilot(monkeypatch, prices, automatic=True, expiry="2026-12-31T15:01:01Z")
    _tick(p, 60)
    load = PilotSignals._load

    def delay(signals):
        checkpoint = load(signals)
        p.ib.now += timedelta(seconds=2)
        return checkpoint

    class DelayedQuotes(dict):
        def __getitem__(self, key):
            if key == "DBMF":
                p.ib.now += timedelta(seconds=2)
            return super().__getitem__(key)

    if source == "signal":
        _after_binding(monkeypatch, lambda: monkeypatch.setattr(PilotSignals, "_load", delay))
    else:
        _after_binding(monkeypatch, lambda: monkeypatch.setattr(p, "books", DelayedQuotes(p.books)))
    assert _run(p).status == "blocked" and not p.ib.writes


@pytest.mark.parametrize("automatic", [True, False])
def test_stop_at_last_tick_survives_rebound(monkeypatch, prices, automatic):
    from quant_platform_kit.common.pilot_reservations import _parse

    p = _pilot(monkeypatch, prices, automatic=automatic)
    _tick(p, 60)
    assert _run(p).evidence.smoke
    _fill(p)
    p.books["DBMF"] = 15.01
    _tick(p, 60)
    _after_binding(monkeypatch, lambda: p.books.update(DBMF=15.))
    _run(p)
    store = support.GcsPilotCapStateStore(p.ns.capital_state)
    assert len(p.ib.writes) == 1
    state = _parse(store.load()[0])
    assert (state.history if automatic else state.sleeve)["trend_ended"]
    p.books["DBMF"] = 20.
    _tick(p, 60)
    _run(p)
    assert all(c.symbol != "DBMF" or o.action == "SELL" for c, o in p.ib.writes[1:])


def test_end_does_not_oversell_after_owner_sale(monkeypatch, prices):
    p = _pilot(monkeypatch, prices, automatic=True)
    _tick(p, 60)
    _manual(p, "SHY", 20, "manual")
    p.ib.values["NetLiquidation"].value = "1900"
    _roll(p, NOW.replace(year=2027, month=1, day=4), retain=True, pnl=-100)
    p.ib.executions = []
    _tick(p, 60)
    _after_binding(monkeypatch, lambda: _manual(p, "SHY", -10, "second"))
    assert _run(p).status == "blocked" and not p.ib.writes
    assert p.ib.positions[0].position == 10


@pytest.mark.parametrize("choice", ["full", "simplified"])
def test_signed_orders_in_both_steps(monkeypatch, prices, choice):
    from quant_platform_kit.common.pilot_reservations import _parse

    p = _pilot(monkeypatch, prices, automatic=True)
    if choice == "simplified":
        p.books.update(SPYM=500., QNDX=500., IEF=500., GLDM=500., XLK=500.)
        monkeypatch.setattr("interactive_brokers_platform.application.v2_pilot_automatic.FULL_BOOK_DISTANCE", 10)
    jan, feb = NOW.replace(year=2027, month=1, day=4), NOW.replace(year=2027, month=2, day=1)
    for series in prices.values():
        series.update({day: 100. for day in history.sessions(feb.date()) if day > jan.date()})
    for n, opening in enumerate([None, jan, feb]):
        if opening:
            loss = -50 if opening == feb else 0
            p.ib.values["NetLiquidation"].value = str(2000 + loss)
            _roll(p, opening, retain=True, pnl=loss)
            p.ib.executions = []
        _tick(p, 60)
        result = _run(p)
        state = _parse(support.GcsPilotCapStateStore(p.ns.capital_state).load()[0])
        tier = "CAPITAL_PRESERVATION" if n == 2 else p.tier
        assert state.history["step"] == (2 if n == 2 else 1)
        signal = states.load_signal(p.ns.signal_state, p.runtime.registration_sha256, tier)[0]
        assert signal.book["choice"] == choice, signal.book
        assert result.status == "completed" and result.evidence.submitted, result.reasons
        assert result.evidence.smoke == (n == 0)
        _fill(p)
