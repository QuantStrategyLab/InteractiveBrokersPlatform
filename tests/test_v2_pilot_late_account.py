"""Account callbacks between the final download and broker dispatch."""

from types import SimpleNamespace

import pytest
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardRejected

from interactive_brokers_platform.application.v2_pilot_decision import PilotPlanning
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests.pilot_live_support import Harness
from tests.test_v2_pilot_facts import DAY
from tests.test_v2_pilot_sell_after_loss_lock import _hold, _sell


def _emit(ib, changes):
    for tag, value in changes:
        ib.accountValueEvent.emit(SimpleNamespace(account=ib.accounts[0], currency="USD", modelCode="",
                                                    tag=tag, value=value))


def _at_confirm(monkeypatch, pilot, changes):
    confirm = PilotPlanning.confirm

    def late(planning, *args):
        confirm(planning, *args)
        _emit(pilot.ib, changes)

    monkeypatch.setattr(PilotPlanning, "confirm", late)


@pytest.mark.parametrize("paper", [False, True])
@pytest.mark.parametrize("tag,low", [("SettledCash", "102.99"), ("SettledCashByDate", "20261208:120,20261209:102")])
def test_lowest_settled_callback_includes_fee_and_reserve(monkeypatch, paper, tag, low):
    pilot = Harness(monkeypatch, paper=paper, smoke_complete=True)
    pilot.initialize()
    _at_confirm(monkeypatch, pilot, [(tag, low), ("SettledCash", "1000")])
    result = run_pilot_rehearsal(signal_date=DAY, runtime=pilot.runtime) if paper else pilot.run()
    assert result.status == "blocked" and "PILOT_SETTLED_CASH" in result.reasons
    assert not pilot.ib.writes and not pilot.risk.read_state().pending
    assert result.evidence.decision.final.settled_cash_usd.result == "failed"
    assert not len(pilot.ib.accountValueEvent)


@pytest.mark.parametrize("loss", [19, 20, 60])
def test_loss_during_confirming_book_read_survives_rebound(monkeypatch, loss):
    pilot = Harness(monkeypatch, smoke_complete=True)
    pilot.initialize()
    ib = pilot.ib
    read = ib.reqPositions

    def qualify():
        positions = []

        def after_download():
            positions.append(1)
            if len(positions) == 2:
                _emit(ib, [("$LEDGER-NetLiquidationByCurrency", str(1000 - loss)), ("UnrealizedPnL", str(-loss)),
                           ("NetLiquidation", "1000"), ("UnrealizedPnL", "0")])
            return read()

        monkeypatch.setattr(ib, "reqPositions", after_download)

    ib.on_qualify = qualify
    result = pilot.run()
    assert result.status == "blocked" and not ib.writes
    state = pilot.risk.read_state()
    assert bool(state.daily_latched_at) == (loss >= 20)
    assert bool(state.max_loss_latched_at) == (loss >= 50)
    assert not state.pending


@pytest.mark.parametrize("tag,value", [("NetLiquidation", "970"), ("$LEDGER-RealizedPnL", "-30")])
def test_one_loss_source_still_refuses_a_buy(monkeypatch, tag, value):
    pilot = Harness(monkeypatch, smoke_complete=True)
    pilot.initialize()
    _at_confirm(monkeypatch, pilot, [(tag, value)])
    assert pilot.run().status == "blocked" and not pilot.ib.writes
    assert pilot.risk.read_state().daily_latched_at


def test_late_improvement_cannot_fund_a_refused_buy(monkeypatch):
    pilot = Harness(monkeypatch, smoke_complete=True)
    pilot.initialize()
    pilot.ib.on_qualify = lambda: setattr(pilot.ib.values["SettledCash"], "value", "102")
    _at_confirm(monkeypatch, pilot, [("SettledCash", "1000")])
    assert pilot.run().reasons == ("PILOT_SETTLED_CASH",)
    assert not pilot.ib.writes and not pilot.risk.read_state().pending


def test_late_cash_and_loss_do_not_stop_reduction(monkeypatch):
    pilot = Harness(monkeypatch, smoke_complete=True)
    pilot.initialize()
    _hold(pilot, 4, _sell())
    _at_confirm(monkeypatch, pilot, [("SettledCash", "0"), ("NetLiquidation", "940"), ("RealizedPnL", "-60")])
    assert pilot.run().status == "completed"
    assert [order.action for _, order in pilot.ib.writes] == ["SELL"]


def test_late_updates_still_cover_buy_at_exact_boundary(monkeypatch):
    pilot = Harness(monkeypatch, smoke_complete=True)
    pilot.initialize()
    _at_confirm(monkeypatch, pilot, [("SettledCash", "103")])
    assert pilot.run().status == "completed"
    assert len(pilot.ib.writes) == 1 and not len(pilot.ib.accountValueEvent)


def test_late_nav_no_longer_covers_two_shares_at_the_target(monkeypatch):
    pilot = Harness(monkeypatch, smoke_complete=True)
    pilot.initialize()
    _at_confirm(monkeypatch, pilot, [("NetLiquidation", "982"), ("RealizedPnL", "-18")])
    result = pilot.run()
    assert "PILOT_TARGET_MISMATCH" in result.reasons and not pilot.ib.writes
    assert not pilot.risk.read_state().pending


def test_another_refusal_cannot_discard_a_late_loss(monkeypatch):
    pilot = Harness(monkeypatch, smoke_complete=True)
    pilot.initialize()
    confirm = PilotPlanning.confirm

    def refused(planning, *args):
        _emit(pilot.ib, [("NetLiquidation", "940"), ("UnrealizedPnL", "-60"),
                         ("NetLiquidation", "1000"), ("UnrealizedPnL", "0")])
        raise SessionGuardRejected("PILOT_LIMIT_DEVIATION")

    monkeypatch.setattr(PilotPlanning, "confirm", refused)
    assert "PILOT_LIMIT_DEVIATION" in pilot.run().reasons
    state = pilot.risk.read_state()
    assert state.daily_latched_at and state.max_loss_latched_at
    monkeypatch.setattr(PilotPlanning, "confirm", confirm)
    assert pilot.run().status == "blocked" and not pilot.ib.writes


@pytest.mark.parametrize("loss", [False, True])
def test_invalid_duplicate_cannot_clear_valid_loss(monkeypatch, loss):
    pilot = Harness(monkeypatch, smoke_complete=True)
    pilot.initialize()
    updates = [("NetLiquidation", "940"), ("UnrealizedPnL", "-60")] if loss else []
    updates += [("UnrealizedPnL", "NaN"), ("NetLiquidation", "1000"), ("UnrealizedPnL", "0")]
    with monkeypatch.context() as mp:
        _at_confirm(mp, pilot, updates)
        assert pilot.run().status == "blocked" and not pilot.ib.writes
    state = pilot.risk.read_state()
    assert bool(state.daily_latched_at) == bool(state.max_loss_latched_at) == loss
    if loss:
        assert pilot.run().status == "blocked" and not pilot.ib.writes
