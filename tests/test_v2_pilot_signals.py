"""Compare the pilot with #1111 using distinct Flex closes and current broker NAV."""

from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import Mock

import pytest
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.portfolio_book.weights import SIMPLIFIED_EXPOSURE
from quant_platform_kit.risk.capital_scaling import RiskAction

from interactive_brokers_platform.application import v2_paper_autonomous_route as route
from interactive_brokers_platform.application import v2_pilot_signal_inputs as history
from interactive_brokers_platform.application.v2_paper_service import V2QuoteSnapshot, plan_v2_paper_cycle
from interactive_brokers_platform.application.v2_paper_state_store import V2PersistedState
from interactive_brokers_platform.application.v2_pilot_signal_state import advance
from interactive_brokers_platform.application.v2_pilot_signals import PilotSignals
from interactive_brokers_platform.entrypoints.v2_pilot_live import run_pilot_live
from tests.pilot_live_support import Harness, initial_signal
from tests.test_v2_autonomous_cycle import Claims, Store, config
from tests.test_v2_pilot_config import ACCOUNT, NOW, TABLE
from tests.test_v2_pilot_facts import DAY, PRIOR, FakeIB
from tests.test_v2_pilot_plan import LIMITS, _snapshot, _working

OPEN = datetime(2026, 12, 1, 15, tzinfo=timezone.utc)
SIGNAL = date(2026, 11, 30)


def _history(monkeypatch, close=110.0):
    history.signal_inputs.cache_clear()
    monkeypatch.setenv("TIINGO_API_KEY", "synthetic")
    days = history.sessions(OPEN.date())

    def get(url, *, params, headers, timeout, allow_redirects):
        assert not allow_redirects and timeout == 15 and headers == {"Authorization": "Token synthetic"}
        assert params == {"startDate": "2025-11-28", "endDate": SIGNAL.isoformat(), "format": "json"}
        symbol = url.split("/")[-2]
        rows = [
            {"date": d.isoformat(), "adjClose": close if d == SIGNAL and symbol == "SPY" else 100.0}
            for d in days if params["startDate"] <= d.isoformat() <= params["endDate"]
        ]
        return Mock(status_code=200, json=lambda: rows)

    mock = Mock(side_effect=get)
    monkeypatch.setattr(history.requests, "get", mock)
    return mock


def _candidate(day, nav):
    return replace(PRIOR, trade_date=day, flex_through=history.signal_date_for(day), day_start_nav_usd=Decimal(nav))


def _bound(monkeypatch, state, now):
    pilot = Harness(monkeypatch)
    uri = pilot.ns.signal_state
    store = GcsPilotCapStateStore(uri)
    assert store.compare_and_set(state.dump("c" * 64), 0)
    return PilotSignals(uri, "c" * 64, state.risk_tier, TABLE, lambda: now), store


def _book(nav, price, *, shares=None, cash=990):
    holdings = {TABLE[s]: Decimal(n) for s, n in (shares or {}).items()}
    available = Decimal(cash) - LIMITS.cash_reserve_usd - LIMITS.fee_buffer_usd
    snapshot = _snapshot(holdings=holdings, settled=str(cash), available=str(available))
    exposure = snapshot.risk.exposure
    ask = Decimal(str(price))
    quotes = {s: replace(q, bid=ask - 1, ask=ask) for s, q in exposure.quotes.items()}
    exposure = replace(exposure, trade_date=OPEN.date(), observed_at=OPEN, nav_usd=Decimal(str(nav)), quotes=quotes)
    return replace(snapshot, risk=replace(snapshot.risk, exposure=exposure))


def _reference(state, nav, price, rebalance=True, missing=None, *, shares=None, cash=None):
    inputs = route._signal_inputs(route._sessions(OPEN))
    return plan_v2_paper_cycle(
        config=config(frozen_paper_nav_usd=state.hwm.equity_usd).to_service_config(),
        prior_hwm_state=state.hwm, prior_scaling_state=state.scaling.state,
        prior_net_deposits_usd=state.scaling.nav_s, ending_equity_usd=nav, settled_cash_usd=nav if cash is None else cash,
        prior_regime_risk_on=state.regime_risk_on, current_shares=shares or {}, rebalance=rebalance,
        prices_usd={s: price for s in TABLE if s != missing},
        quotes={s: V2QuoteSnapshot(s, price, price) for s in TABLE}, **inputs,
    )


def _effective(expected):
    """The old service keeps the simplified book at full exposure; the current rule halves it."""
    weights = expected.effective_target_weights
    if not expected.used_simplified_fallback:
        return weights
    risky = {s: w * SIMPLIFIED_EXPOSURE for s, w in weights.items() if s != "SHY"}
    return risky | {"SHY": 1 - sum(risky.values())}


def _same(actual, expected):
    assert actual.full_target_weights == expected.full_target_weights
    assert actual.effective_target_weights == pytest.approx(_effective(expected), abs=1e-12)
    assert actual.is_valid == expected.ok
    assert actual.reason_codes == expected.fail_closed_reasons


def _paper_equity(nav):
    ib = FakeIB()
    ib.values["NetLiquidation"].value = str(nav)
    return route._account_usd(ib.accountValues(), ACCOUNT, "NetLiquidation")


@pytest.mark.parametrize("peak,nav,extra,cash,before,after", [
    (1.249, 9983.60, {"SHY": 70}, 1800, RiskAction.YELLOW, RiskAction.PAUSE_NEW_MONEY),
    (1.428, 9987.20, {"GLD": 34}, 3600, RiskAction.PAUSE_NEW_MONEY, RiskAction.NO_NEW_RISK),
])
def test_current_equity_crosses_od12_threshold_before_rebalance(monkeypatch, peak, nav, extra, cash, before, after):
    _history(monkeypatch, 100)
    old = initial_signal(SIGNAL, 10000.0, peak_index=peak)
    assert old.scaling.action is before
    shares = {"QLD": 31, "QQQ": 9, "IEF": 15, "SCHD": 39} | extra
    expected = _reference(old, _paper_equity(nav), 49.90, shares=shares, cash=cash)
    assert expected.ok and not expected.order_intents
    state = advance(old, _candidate(OPEN.date(), 10000), ending_equity_usd=nav)
    assert expected.hwm_update and state.hwm == expected.hwm_update.next_state
    provider, store = _bound(monkeypatch, state, OPEN)
    checkpoint = store.load()
    decision = provider.build_scaling_reader()()
    assert decision == expected.scaling_decision and decision.action is after
    book = _book(nav, 49.90, shares=shares, cash=cash)
    _same(provider.read_weights(SIGNAL, decision, book), expected)
    assert store.load() == checkpoint


def test_non_rebalance_hold_survives_equity_recovery_at_month_open(monkeypatch):
    _history(monkeypatch, 100)
    old = initial_signal(date(2026, 11, 27), 10000.0, peak_index=1.428)
    previous = V2PersistedState(
        **asdict(old.hwm), cumulative_net_deposits_usd=10000.0, prior_regime_risk_on=True,
    )
    updated, scaled = route._daily_risk(
        previous, old.scaling.state, _paper_equity(9987.20), old.risk_tier, old.trade_date.isoformat(),
        (OPEN - timedelta(days=1)).isoformat(),
    )
    held = advance(old, _candidate(SIGNAL, 10000), ending_equity_usd=9987.20)
    assert held.scaling.state == scaled and scaled.hold
    assert all(getattr(updated, k) == v for k, v in asdict(held.hwm).items())
    shares = {"QLD": 31, "QQQ": 9, "IEF": 15, "SCHD": 39, "GLD": 34}
    expected = _reference(held, _paper_equity(10000), 50, shares=shares, cash=3600)
    state = advance(held, _candidate(OPEN.date(), 10000), ending_equity_usd=10000)
    provider, store = _bound(monkeypatch, state, OPEN)
    checkpoint = store.load()
    decision = provider.build_scaling_reader()()
    assert decision == expected.scaling_decision and decision.state.hold and decision.drawdown < 0.30
    assert expected.ok and not expected.order_intents
    _same(provider.read_weights(SIGNAL, decision, _book(10000, 50, shares=shares, cash=3600)), expected)
    assert store.load() == checkpoint


@pytest.mark.parametrize("prior,close,regime", [
    (True, 100, True), (False, 100, False), (True, 90, False), (False, 110, True),
])
@pytest.mark.parametrize("nav,price,fallback", [(50000, 10, False), (1000, 500, True)])
def test_rebalance_equivalence(monkeypatch, prior, close, regime, nav, price, fallback):
    get = _history(monkeypatch, close)
    old = initial_signal(SIGNAL, float(nav), prior)
    expected = _reference(old, nav, price)
    assert expected.ok and expected.used_simplified_fallback is fallback
    state = advance(old, _candidate(OPEN.date(), nav - 1), ending_equity_usd=nav)
    assert state.regime_risk_on is regime and state.last_rebalance_signal_date == SIGNAL
    provider, store = _bound(monkeypatch, state, OPEN)
    before = store.load()
    get.reset_mock()
    history.signal_inputs.cache_clear()  # Simulate a fresh execution process after roll.
    read = provider.build_scaling_reader()
    assert read() == expected.scaling_decision
    actual = provider.read_weights(SIGNAL, read(), _book(nav, price))
    _same(actual, expected)
    assert sorted(c.args[0].split("/")[-2] for c in get.call_args_list) == sorted(TABLE)
    assert store.load() == before


def test_missing_execution_ask_preserves_signal_symbol_reason(monkeypatch):
    _history(monkeypatch)
    old = initial_signal(SIGNAL)
    state = advance(old, _candidate(OPEN.date(), 999), ending_equity_usd=1000)
    provider, _ = _bound(monkeypatch, state, OPEN)
    book = _book(1000, 10)
    quotes = dict(book.risk.exposure.quotes)
    quotes.pop("GLDM")
    book = replace(book, risk=replace(book.risk, exposure=replace(book.risk.exposure, quotes=quotes)))
    expected = _reference(old, 1000, 10, missing="GLD")
    actual = provider.read_weights(SIGNAL, provider.build_scaling_reader()(), book)
    assert not actual.is_valid and "INVALID_PRICE_GLD" in actual.reason_codes
    _same(actual, expected)


@pytest.mark.parametrize("working", [False, True])
def test_non_rebalance_runs_route_zero_order_day_and_daily_risk(monkeypatch, working):
    get = _history(monkeypatch)
    old = advance(initial_signal(SIGNAL), _candidate(OPEN.date(), 999), ending_equity_usd=1000)
    day = OPEN.date() + timedelta(days=1)
    expected = _reference(old, 990, 20, rebalance=False)
    get.reset_mock()
    previous = V2PersistedState(
        **asdict(old.hwm), cumulative_net_deposits_usd=old.scaling.nav_s,
        prior_regime_risk_on=old.regime_risk_on, last_signal_date=SIGNAL.isoformat(),
    )
    updated, scaled = route._daily_risk(
        previous, old.scaling.state, 990, old.risk_tier, OPEN.date().isoformat(), OPEN.isoformat(),
    )
    states = Store()
    states.generation = 1
    states.state = replace(previous, last_signal_date=None)
    result = route._zero_order_day(
        config(signal_date=OPEN.date().isoformat(), frozen_paper_nav_usd=1000, dry_run_only=False), states, Claims(),
        {"ending_equity_usd": 990, "has_working_orders": working},
    )
    state = advance(old, _candidate(day, 1000), ending_equity_usd=990)
    assert state.weights == old.weights and state.regime_risk_on == old.regime_risk_on
    assert state.last_rebalance_signal_date == SIGNAL
    provider, store = _bound(monkeypatch, state, OPEN + timedelta(days=1))
    before = store.load()
    snapshot = _snapshot(holdings={"QLD": Decimal(5)}, working=(_working("buy", 1),) if working else ())
    snapshot = replace(snapshot, risk=replace(snapshot.risk, exposure=replace(snapshot.risk.exposure, trade_date=day)))
    scaling = provider.build_scaling_reader()()
    weights = provider.read_weights(OPEN.date(), scaling, snapshot)
    plan = provider.plan(OPEN.date(), snapshot, LIMITS, scaling)
    assert plan.is_valid == weights.is_valid == result.ok
    assert weights.reason_codes == plan.reason_codes == ((result.reason_code,) if result.reason_code else ())
    assert not plan.orders and result.orders_placed == 0
    if not working:
        _same(weights, expected)
        assert not plan.rebalance and not plan.targets and not plan.frozen_targets
        assert all(getattr(updated, k) == getattr(states.state, k) == v for k, v in asdict(state.hwm).items())
        assert state.scaling.state == scaled
        assert states.state.prior_regime_risk_on == state.regime_risk_on
    assert store.load() == before
    get.assert_not_called()


@pytest.mark.parametrize("fault", ["key", "blank", "timeout", "redirect", "partial", "duplicate", "bool", "nan", "spy"])
def test_bad_history_never_reuses_the_rolls_weights(monkeypatch, fault):
    get = _history(monkeypatch)
    state = advance(initial_signal(SIGNAL), _candidate(OPEN.date(), 999), ending_equity_usd=1000)
    provider, _ = _bound(monkeypatch, state, OPEN)
    original = get.side_effect

    def fail(url, **kwargs):
        response = original(url, **kwargs)
        rows = response.json()
        if fault == "timeout":
            raise TimeoutError
        if fault == "redirect":
            response.status_code = 302
        if fault == "partial":
            rows.pop()
        if fault == "duplicate":
            rows.append(rows[-1])
        if fault in ("bool", "nan"):
            rows[-1]["adjClose"] = True if fault == "bool" else float("nan")
        if fault == "spy" and "/SPY/" in url:
            rows.pop(-2)
        return response

    get.side_effect = fail
    history.signal_inputs.cache_clear()
    if fault == "key":
        monkeypatch.delenv("TIINGO_API_KEY")
    if fault == "blank":
        monkeypatch.setenv("TIINGO_API_KEY", " ")
    plan = provider.plan(SIGNAL, _book(1000, 20), LIMITS, provider.build_scaling_reader()())
    assert not plan.is_valid and plan.reason_codes == ("PILOT_SIGNAL_HISTORY_UNAVAILABLE",)
    assert not plan.orders


@pytest.mark.parametrize("stale", [False, True])
def test_cycle_no_claim_no_signal_mutation_and_stale_date_refused(monkeypatch, stale):
    pilot = Harness(monkeypatch)
    pilot.initialize()
    store = GcsPilotCapStateStore(pilot.ns.signal_state)
    before = store.load()
    signals = PilotSignals(pilot.ns.signal_state, "c" * 64, pilot.tier, TABLE, lambda: NOW)
    runtime = replace(pilot.runtime, plan=signals.plan, build_scaling_reader=signals.build_scaling_reader)
    signal = history.signal_date_for(DAY) - timedelta(days=int(stale))
    receipt = run_pilot_live(signal_date=signal, runtime=runtime)
    assert receipt.status == ("blocked" if stale else "completed"), receipt.reasons
    assert receipt.reasons == (("INVALID_SIGNAL_DATE",) if stale else ())
    assert receipt.evidence and not receipt.evidence.planned
    assert store.load() == before and not pilot.ib.writes and not pilot.risk.read_state().pending


def test_signal_follows_xnys_holiday_and_weekend():
    assert history.signal_date_for(date(2027, 1, 4)) == date(2026, 12, 31)


@pytest.mark.parametrize("fault", ["halt", "heartbeat"])
def test_non_rebalance_health_checks_still_apply(monkeypatch, fault):
    p = Harness(monkeypatch)
    p.initialize()
    signals = PilotSignals(p.ns.signal_state, "c" * 64, p.tier, TABLE, lambda: NOW)
    runtime = replace(p.runtime, plan=signals.plan, build_scaling_reader=signals.build_scaling_reader)
    if fault == "halt":
        p.halt["halted"] = True
    else:
        p.heartbeats = []
    receipt = run_pilot_live(signal_date=history.signal_date_for(DAY), runtime=runtime)
    reason = "central_halt" if fault == "halt" else "broker_heartbeat_failed"
    assert receipt.reasons == (reason,) and not p.ib.writes


def test_changed_month_end_cannot_replace_the_checkpoint_during_planning(monkeypatch):
    _history(monkeypatch, close=90)
    old = initial_signal(SIGNAL)
    state = advance(old, _candidate(OPEN.date(), 999), ending_equity_usd=1000)
    provider, store = _bound(monkeypatch, state, OPEN)
    before = store.load()
    _history(monkeypatch, close=110)
    plan = provider.plan(SIGNAL, _book(1000, 5), LIMITS, provider.build_scaling_reader()())
    assert not plan.is_valid and not plan.orders and plan.reason_codes == ("PILOT_SIGNAL_CHANGED",)
    assert store.load() == before


def test_fallback_uses_snapshot_nav_and_asks_and_keeps_pilot_limits(monkeypatch):
    _history(monkeypatch)
    old = initial_signal(SIGNAL)
    state = advance(old, _candidate(OPEN.date(), 1000), ending_equity_usd=1100)
    provider, _ = _bound(monkeypatch, state, OPEN)
    snapshot = _book(1000, 55)
    expected = _reference(old, 1000, 55)
    assert expected.used_simplified_fallback
    read = provider.build_scaling_reader()
    assert not provider.read_weights(SIGNAL, read(), _book(1100, 55)).used_simplified_fallback
    assert not provider.read_weights(SIGNAL, read(), _book(1000, 45)).used_simplified_fallback
    _same(provider.read_weights(SIGNAL, read(), snapshot), expected)
    plan = provider.plan(SIGNAL, snapshot, LIMITS, read())
    assert plan.targets == {TABLE[s]: Decimal(str(v)) for s, v in _effective(expected).items()}
    assert not plan.orders and not plan.is_valid and plan.reason_codes


@pytest.mark.parametrize("spy_close, expected_symbols", [
    (110.0, {"GLDM", "QLD", "QNDX", "SCHD", "SHY", "SPYM"}),
    (80.0, {"GLDM", "IEF", "SCHD", "SHY"}),
])
def test_full_book_is_kept_at_2000_usd_and_real_etf_prices_within_signed_caps(
    monkeypatch, spy_close, expected_symbols,
):
    _history(monkeypatch, close=spy_close)
    old = initial_signal(SIGNAL)
    state = advance(old, _candidate(OPEN.date(), 2000), ending_equity_usd=2000)
    provider, _ = _bound(monkeypatch, state, OPEN)
    real_asks = {
        "GLDM": Decimal("72.12"), "SPYM": Decimal("85.55"), "QNDX": Decimal("22.97"),
        "QLD": Decimal("77.10"), "SCHD": Decimal("34.19"), "XLK": Decimal("168.27"),
        "IEF": Decimal("90.95"), "SHY": Decimal("81.11"),
    }
    limits = replace(
        LIMITS,
        cap_record=replace(
            LIMITS.cap_record,
            signed_at=datetime(2026, 11, 30, 0, tzinfo=timezone.utc),
            valid_until=datetime(2027, 2, 28, 0, tzinfo=timezone.utc),
        ),
        initial_nav_usd=Decimal("2000.00"),
        max_order_notional_usd=Decimal("600.00"),
        max_daily_turnover_usd=Decimal("2000.00"),
        max_position_usd_by_symbol={
            "GLDM": Decimal("900"), "IEF": Decimal("600"), "QLD": Decimal("1000"),
            "QNDX": Decimal("700"), "SCHD": Decimal("800"), "SHY": Decimal("2000"),
            "SPYM": Decimal("600"), "XLK": Decimal("600"),
        },
        nominal_caps={
            "GLDM": Decimal("0.45"), "IEF": Decimal("0.30"), "QLD": Decimal("0.50"),
            "QNDX": Decimal("0.35"), "SCHD": Decimal("0.40"), "SHY": Decimal("1.00"),
            "SPYM": Decimal("0.30"), "XLK": Decimal("0.30"),
        },
        product_leverage_factors={
            "GLDM": 1, "IEF": 1, "QLD": 2, "QNDX": 1, "SCHD": 1, "SHY": 1, "SPYM": 1, "XLK": 1,
        },
        total_nominal_exposure_cap=Decimal("1.0"),
        total_effective_exposure_cap=Decimal("1.5"),
        max_positions=8,
        cash_reserve_usd=Decimal("20.00"),
        fee_buffer_usd=Decimal("5.00"),
        no_trade_band_bps=Decimal("25"),
    )
    base_snapshot = _snapshot(settled="2000", available="1975")
    quotes = {
        s: replace(base_snapshot.risk.exposure.quotes[s], bid=ask - Decimal("0.01"), ask=ask)
        for s, ask in real_asks.items()
    }
    exposure = replace(
        base_snapshot.risk.exposure,
        trade_date=OPEN.date(),
        observed_at=OPEN,
        nav_usd=Decimal("2000"),
        quotes=quotes,
    )
    snapshot = replace(base_snapshot, risk=replace(base_snapshot.risk, exposure=exposure))
    scaling = provider.build_scaling_reader()()
    weights = provider.read_weights(SIGNAL, scaling, snapshot)
    assert weights.used_simplified_fallback is False
    plan = provider.plan(SIGNAL, snapshot, limits, scaling)
    assert plan.is_valid and not plan.reason_codes
    assert set(plan.targets) == expected_symbols
    assert plan.frozen_targets == plan.targets
    assert plan.orders
    assert all(order.symbol in expected_symbols for order in plan.orders)
    assert all(order.quantity * real_asks[order.symbol] <= Decimal("600.00") for order in plan.orders)
