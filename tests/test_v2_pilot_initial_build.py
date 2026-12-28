"""First execution against synthetic monthly history, using the ordinary pilot order path."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
import json
from unittest.mock import Mock

import pytest
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.risk import load_v2_policy

from interactive_brokers_platform.application import v2_pilot_signal_inputs as history
from interactive_brokers_platform.application import v2_pilot_signal_state as signals
from interactive_brokers_platform.application.v2_pilot_signals import PilotSignals, checkpoint_weights
from interactive_brokers_platform.entrypoints.v2_pilot_live import run_pilot_live
from tests import pilot_live_support as support
from tests import test_v2_pilot_month_start as month
from tests.test_v2_pilot_config import NOW, TABLE
from tests.test_v2_pilot_plan import LIMITS
from tests.test_v2_pilot_requote import _tick
from tests.test_v2_pilot_signals import OPEN, SIGNAL, _book, _candidate

DAY = NOW.date()
ANCHOR = date(2026, 9, 30)
PRICES = month.PRICES | dict(SPYM=79.59, QNDX=22.70)


@pytest.fixture
def prices(monkeypatch):
    history.signal_inputs.cache_clear()
    monkeypatch.setenv("TIINGO_API_KEY", "synthetic")
    days = history.sessions(OPEN.date()) + history.sessions(date(2027, 1, 4))
    data = {symbol: dict.fromkeys(days, 100.) for symbol in history.SYMBOLS}

    def get(url, *, params, **kwargs):
        symbol = url.split("/")[-2]
        rows = [{"date": d.isoformat(), "adjClose": px} for d, px in data[symbol].items()
                if params["startDate"] <= d.isoformat()]
        return Mock(status_code=200, json=lambda: rows)

    monkeypatch.setattr(history.requests, "get", get)
    yield data
    history.signal_inputs.cache_clear()


def _fresh(day=DAY):
    return signals.fresh_start(day, replace(LIMITS, initial_nav_usd=Decimal(2000)))


def _pilot(monkeypatch, state):
    month._approvals(monkeypatch)
    now = OPEN if state.trade_date == OPEN.date() else NOW
    prior = replace(support.PRIOR, pilot_start=now.date(), trade_date=now.date(), day_start_nav_usd=Decimal(2000),
                    cash_usd=Decimal(2000), observed_at=now - timedelta(seconds=5),
                    flex_through=history.signal_date_for(now.date()))
    return month._session(monkeypatch, False, PRICES, now, prior, state)


def _run(p):
    return run_pilot_live(signal_date=history.signal_date_for(p.ib.now.date()), runtime=p.runtime)


def _load(p):
    return signals.load_signal(p.ns.signal_state, p.runtime.registration_sha256, p.tier)


@pytest.mark.parametrize("risk_on", [False, True])
def test_first_session_uses_last_decisive_month_then_holds(monkeypatch, prices, risk_on):
    # October and November are in-band. An opposite intra-month move must not set the prior.
    prices["SPY"][ANCHOR] = 110. if risk_on else 90.
    prices["SPY"][date(2026, 10, 15)] = 80. if risk_on else 120.
    expected = signals.portfolio(OPEN.date(), risk_on, load_v2_policy())
    for series in prices.values():
        series[date(2026, 12, 7)] = 10. if risk_on else 300.
    state = _fresh()
    assert state.prior_regime_risk_on is state.regime_risk_on is risk_on
    assert state.weights == expected.target_weights and state.last_rebalance_signal_date == SIGNAL
    for series in prices.values():
        series[date(2026, 12, 7)] = 400. if risk_on else 1.
    assert _fresh() == state
    p = _pilot(monkeypatch, state)
    receipt = _run(p)
    assert receipt.status == "completed", receipt.reasons
    assert receipt.evidence.smoke
    [(contract, order)] = p.ib.writes
    assert order.action == "BUY" and order.totalQuantity == 1 and contract.symbol in TABLE.values()
    active, version = _load(p)
    assert active == replace(state, initial_build=DAY.isoformat()) and version == 2
    assert p.risk.read_state().pending
    # A new adapter with no history cache must reuse the session and the original reservation.
    history.signal_inputs.cache_clear()
    provider = PilotSignals(p.ns.signal_state, p.runtime.registration_sha256, p.tier, TABLE, p.runtime.now)
    p.runtime = replace(p.runtime, plan=provider.plan, build_scaling_reader=provider.build_scaling_reader)
    _run(p)
    assert len(p.ib.writes) == 1 and _load(p) == (active, version)
    assert len(p.risk.read_state().pending) == 1


@pytest.mark.parametrize("day", [OPEN.date(), DAY])
def test_single_rebalance_through_settlement_and_next_session(monkeypatch, prices, day):
    prices["SPY"][ANCHOR] = 110.
    prices["SPY"][SIGNAL] = 110.
    state = _fresh(day)
    p = _pilot(monkeypatch, state)
    for step in range(12):
        if step:
            _tick(p, 300)
        receipt = _run(p)
        assert receipt.status == "completed", receipt.reasons
        if not receipt.evidence.submitted:
            break
        assert receipt.evidence.smoke == (step == 0)
        month._limits(p, PRICES, receipt)
        month._fill(p)
    assert len(p.ib.writes) == 8 and not p.risk.read_state().pending
    assert _run(p).status == "completed" and len(p.ib.writes) == 8
    active, version = _load(p)
    assert version == 2 and active == replace(state, initial_build=None if day == OPEN.date() else day.isoformat())
    tomorrow = signals.advance(active, _candidate(day + timedelta(days=1), 2000), ending_equity_usd=1999.)
    assert tomorrow.initial_build is None and tomorrow.hwm.underwater_sessions == 1
    assert not checkpoint_weights(tomorrow, _book(2000, 20), signals.scaling_decision(tomorrow.scaling), TABLE).rebalance


def test_delayed_first_execution_and_next_month(prices):
    prices["SPY"][ANCHOR] = 90.
    state = _fresh(date(2026, 12, 30))
    close = date(2026, 12, 31)
    rolled = signals.advance(state, _candidate(close, 2000), ending_equity_usd=2000.)
    assert rolled.initial_build == "pending" and rolled.regime_risk_on is False
    built = replace(rolled, initial_build=close.isoformat())
    prices["SPY"][close] = 110.
    next_day = date(2027, 1, 4)
    opened = signals.advance(built, _candidate(next_day, 2000), ending_equity_usd=1999.)
    assert opened.initial_build is None and opened.last_rebalance_signal_date == close
    assert opened.prior_regime_risk_on is False and opened.regime_risk_on is True
    assert opened.hwm.underwater_sessions == 1
    assert opened == signals.advance(replace(built, initial_build=None), _candidate(next_day, 2000),
                                     ending_equity_usd=1999.)


@pytest.mark.parametrize("fault", ["undetermined", "missing_prior", "missing_month_end", "stale", "invalid"])
def test_bad_registration_history_refuses(prices, fault):
    if fault != "undetermined":
        prices["SPY"][ANCHOR] = 110.
    if fault == "missing_prior":
        del prices["SPY"][date(2025, 12, 31)]
    if fault == "missing_month_end":
        del prices["GLD"][date(2026, 10, 30)]
    if fault == "stale":
        del prices["SPY"][SIGNAL]
    if fault == "invalid":
        prices["SPY"][ANCHOR] = float("nan")
    with pytest.raises(signals.SignalError, match="PILOT_SIGNAL_HISTORY_UNAVAILABLE"):
        _fresh()


@pytest.mark.parametrize("fault", ["missing", "changed", "lost_ack"])
def test_no_order_on_unverified_build(monkeypatch, prices, fault):
    prices["SPY"][ANCHOR] = 110.
    p = _pilot(monkeypatch, _fresh())
    if fault == "missing":
        del prices["GLD"][SIGNAL]
    elif fault == "changed":
        prices["SPY"][SIGNAL] = 80.
    else:
        write = GcsPilotCapStateStore.compare_and_set

        def lose_ack(store, text, version):
            result = write(store, text, version)
            if "initial_build" in text:
                assert result
                raise TimeoutError
            return result

        monkeypatch.setattr(GcsPilotCapStateStore, "compare_and_set", lose_ack)
    result = _run(p)
    assert result.status == "blocked"
    if fault == "lost_ack":
        assert json.loads(p.objects[p.runtime.lease_state])["state"] == "held"
        assert _run(p).reasons == ("PILOT_RUN_LEASE_UNAVAILABLE",)
    else:
        assert result.reasons == (("PILOT_SIGNAL_CHANGED",) if fault == "changed"
                                  else ("PILOT_SIGNAL_HISTORY_UNAVAILABLE",))
    assert _load(p)[1] == 2 and not p.ib.writes and not p.risk.read_state().pending
