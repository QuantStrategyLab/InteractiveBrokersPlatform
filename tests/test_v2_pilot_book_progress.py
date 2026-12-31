"""A pilot fill may arrive between reads or before a cancelled order is recovered."""

import pytest

from tests.test_v2_pilot_per_call import _call, _fill_buy
from tests.test_v2_pilot_reconnect import _reconnect
from tests.test_v2_pilot_requote import _restart, _start, _tick, _working


@pytest.mark.parametrize("reported", [1, 2])
def test_cancel_after_partial_fill_reconnects_without_callback(monkeypatch, reported):
    pilot = _start(monkeypatch)
    _tick(pilot, 301)
    _fill_buy(pilot, 1)
    _working(pilot, 1)
    _call(pilot, 0)
    assert len(pilot.ib.cancels) == 1
    pending = pilot.risk.read_state().pending
    cached = _reconnect(pilot, reported, "Cancelled")
    assert not cached.orderStatus.avgFillPrice
    if reported != 1:
        assert pilot.run().status == "blocked"
        assert pilot.risk.read_state().pending == pending
    else:
        _call(pilot, 0, settled=True)
        state = pilot.risk.read_state()
        assert state.filled_turnover_usd == 10 and not state.review_required
        assert len(state.fills) == 1
    assert len(pilot.ib.writes) == len(pilot.ib.cancels) == 1


@pytest.mark.parametrize("fault", [None, "reference", "quantity", "position", "limit", "price"])
def test_fill_during_confirmation_only_retries_proven_progress(monkeypatch, fault):
    pilot = _start(monkeypatch)
    pending = pilot.risk.read_state().pending
    _tick(pilot, 300)
    ib = pilot.ib
    read = ib.reqPositions
    calls = 0

    def positions():
        nonlocal calls
        calls += 1
        if calls == 2:
            _fill_buy(pilot, 1)
            trade = _working(pilot, 2 if fault == "quantity" else 1)
            if fault == "reference":
                ib.executions[0].execution.orderRef = "other"
            if fault == "price":
                ib.executions[0].execution.price += 1
            if fault == "position":
                ib.positions.clear()
            if fault == "limit":
                trade.order.lmtPrice += 1
        return read()

    with monkeypatch.context() as mp:
        mp.setattr(ib, "reqPositions", positions)
        assert pilot.run().status == "blocked"
    state = pilot.risk.read_state()
    assert calls == 2 and state.pending == pending and not ib.cancels and len(ib.writes) == 1
    if fault:
        assert state.review_required and state.last_gap_at
        return
    assert state.last_gap_at is None
    _restart(pilot)
    _tick(pilot, 299)
    _working(pilot, 1)
    _call(pilot, 0)
    assert len(pilot.ib.cancels) == 1
    _reconnect(pilot, 1, "Cancelled")
    _call(pilot, 0, settled=True)
    state = pilot.risk.read_state()
    assert state.filled_turnover_usd == 10 and not state.review_required and len(pilot.ib.writes) == 1


def test_full_fill_between_reads_keeps_loss_and_waits_for_settlement(monkeypatch):
    pilot = _start(monkeypatch)
    _tick(pilot, 300)
    ib = pilot.ib
    ib.values["NetLiquidation"].value = "970"
    ib.values["UnrealizedPnL"].value = "-30"
    refresh = ib.reqAccountUpdates

    def during(account):
        refresh(account)
        _fill_buy(pilot)

    with monkeypatch.context() as mp:
        mp.setattr(ib, "reqAccountUpdates", during)
        assert pilot.run().status == "blocked"
    state = pilot.risk.read_state()
    assert state.pending and state.daily_latched_at and not state.last_gap_at
    ib.values["NetLiquidation"].value = "1000"
    ib.values["UnrealizedPnL"].value = "0"
    _reconnect(pilot, 10, "Filled")
    pilot.run()
    state = pilot.risk.read_state()
    assert not state.pending and state.daily_latched_at and not state.last_gap_at
    assert state.filled_turnover_usd == 100 and len(pilot.ib.writes) == 1
