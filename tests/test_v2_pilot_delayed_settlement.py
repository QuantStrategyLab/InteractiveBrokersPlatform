"""Offline delayed orders, cancellation proofs, loss gates and the next session."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from functools import partial
import json

import pytest
from ib_insync import Position, Stock
from quant_platform_kit.common.execution_state import AccountSubmissionError
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardRejected
from quant_platform_kit.risk.pilot_live_cap import parse_pilot_cap_record

from interactive_brokers_platform.application.v2_pilot_live_factory import _PilotCycle
from interactive_brokers_platform.application.v2_pilot_run_lease import PilotSession
from interactive_brokers_platform.application.v2_pilot_smoke import smoke_pending
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests import pilot_live_support as support
from tests import test_v2_pilot_month_start as month
from tests.test_v2_pilot_day_roll import NEXT, _harness, _next, _report
from tests.test_v2_pilot_delayed_flow import SIMPLE, _streams
from tests.test_v2_pilot_facts import DAY
from tests.test_v2_pilot_fuse import _save
from tests.test_v2_pilot_live_working_settlement import _breach
from tests.test_v2_pilot_per_call import _call, _configure, _fill_buy
from tests.test_v2_pilot_requote import _closed, _requests, _tick, _working


def _run(p):
    entry = run_pilot_rehearsal if p.runtime.paper_permit else support.run_pilot_live
    return entry(signal_date=DAY, runtime=p.runtime)


def _hold(p, shares, price, capital=1000):
    stock = Stock("QLD", "SMART", "USD", conId=support.LIMITS["execution_universe"]["QLD"]["con_id"],
                  primaryExchange="TEST")
    p.ib.positions = [Position(p.ns.account_id, stock, shares, price)]
    cash = D(capital) - shares * D(str(price))
    p.seed_baseline = partial(p.seed_baseline, positions={"QLD": shares}, cash_usd=cash)
    for tag in ("TotalCashValue", "SettledCash"):
        p.ib.values[tag].value = str(cash)


@pytest.mark.parametrize("paper", [False, True])
def test_buffered_holdings_refuse_fourth_buy(monkeypatch, paper):
    prices = SIMPLE | dict(QLD=70.50, SHY=68.40)
    month._close_limit(monkeypatch)

    def configure(p, targets):
        _hold(p, 13, 67.50, 2000)
        _streams(monkeypatch, p, prices)
        _configure(p, targets)
        _breach(p, "2039", "39")

    monkeypatch.setattr(month, "_configure", configure)
    p = month._month(monkeypatch, paper, prices)
    for step, expected in enumerate([("SCHD", 1), ("SCHD", 9), ("SHY", 8)]):
        result = month._run(p)
        assert result.status == "completed" and result.evidence.smoke == (step == 0)
        contract, order = p.ib.writes[-1]
        assert (contract.symbol, order.totalQuantity) == expected and order.action == "BUY"
        # Fill at the ask, preserving the original buffered order and the opening QLD lot.
        month._fill(p)
        for row in p.ib.executions:
            row.execution.price = prices[row.contract.symbol]
        p.ib.positions[-1] = p.ib.positions[-1]._replace(avgCost=prices[contract.symbol])
        cash = D("1122.50") - sum(D(str(row.execution.price)) for row in p.ib.executions)
        for tag in ("TotalCashValue", "SettledCash"):
            p.ib.values[tag].value = str(cash)
        _tick(p, 300)
        _breach(p, "2066.56", "66.56")
    result = month._run(p)
    assert result.reasons == ("PILOT_CAP_LIMIT",), result.reasons
    assert len(p.ib.writes) == 3 and not p.risk.read_state().pending


def _pilot(monkeypatch, paper, *, held=0):
    expiry = "2026-12-12T00:00:00Z"
    cap = json.dumps(json.loads(support.CAP) | dict(valid_until=expiry))
    monkeypatch.setattr(support, "CAP", cap)
    # Scale the 1% daily limit and 0.25% fee to the synthetic USD 1,000 account.
    monkeypatch.setattr(support, "LIMITS", support.LIMITS | dict(
        valid_until=expiry, cap_record_digest=parse_pilot_cap_record(cap).digest,
        max_daily_loss_usd="10", fee_buffer_usd="2.50",
    ))
    p = support.Harness(monkeypatch, paper=paper, streaming=True, smoke_complete=bool(held))
    p.runtime = replace(p.runtime, max_observation_gap=timedelta(seconds=1200))
    if held:
        _hold(p, held, 20)
    _streams(monkeypatch, p, {"QLD": 20.})
    _configure(p, {"QLD": .1})
    return p


@pytest.mark.parametrize("paper", [False, True])
@pytest.mark.parametrize("held,side", [(2, "BUY"), (8, "SELL")])
@pytest.mark.parametrize("loss", [D("5.50"), D(8), D(12), D(48), D(51)])
def test_loss_does_not_trap_a_resting_order(monkeypatch, paper, held, side, loss):
    p = _pilot(monkeypatch, paper, held=held)
    _call(p, 1)
    assert p.ib.writes[0][1].action == side
    _working(p)
    p.runtime = replace(p.runtime, _working={})
    _breach(p, str(1000 - loss), str(-loss))
    _tick(p, 301)
    assert _call(p, 0).cancel_calls == 1
    state = p.risk.read_state()
    assert bool(state.daily_latched_at) == (loss >= 10)
    assert bool(state.max_loss_latched_at) == (loss >= 50)
    assert len(state.pending) == 1 and not state.review_required
    assert _call(p, 0).cancel_calls == 0
    _closed(p)
    _tick(p, 300)
    _call(p, 0, settled=True)
    assert len(p.ib.writes) == len(p.ib.cancels) == len(_requests(p)) == 1
    assert not p.risk.session.read_state()["risk_reservations"]
    # After release the working fee disappears. At 0.8% the new fee alone still blocks both sides.
    if loss in (8, 48) or (side == "BUY" and loss >= 10):
        receipt = _run(p)
        projected = {8: "PILOT_DAILY_LOSS_LIMIT", 48: "PILOT_MAX_LOSS_LIMIT"}
        assert projected.get(loss, "PILOT_DAILY_LOSS_LATCHED") in receipt.reasons
        assert len(p.ib.writes) == 1 and not p.risk.read_state().pending
    if loss >= 48:
        assert bool(p.risk.read_state().max_loss_latched_at) == (loss >= 50)
        return
    # A daily breach stays latched through the rebound until the verified close.
    if loss == 12:
        assert p.risk.read_state().daily_latched_at
        _breach(p, "1000", "0")
    close = D(p.ib.values["NetLiquidation"].value)
    flex = _report(p, shares=held, cash=str(1000 - 20 * held), closes=[close])
    _next(p, flex)
    result = _run(p)
    assert result.status == "completed", result.reasons
    state = p.risk.read_state()
    assert state.trade_date == NEXT and not state.pending and not state.review_required
    assert not state.daily_latched_at and len(p.ib.writes) == 1


@pytest.mark.parametrize("paper", [False, True])
def test_quiet_trade_refuses_before_roll_nav_then_releases_lease(monkeypatch, paper):
    p = _harness(monkeypatch, paper)
    active = _streams(monkeypatch, p, {"QLD": 50.})
    p.initialize()
    _next(p, start=support.NOW + timedelta(days=1, minutes=20))
    ib = p.ib
    update = ib.waitOnUpdate

    def quiet(*, timeout):
        update(timeout=timeout)
        req, = active
        # The broker clock interval adds one second plus the elapsed read time.
        ib.wrapper.tickString(req, 88, str(int(ib.now.timestamp()) - 2698))
        return True

    ib.waitOnUpdate = quiet
    before = ib.refreshes
    assert _run(p).reasons == ("PILOT_QUOTE_TIME",)
    assert ib.refreshes == before and json.loads(p.objects[p.runtime.lease_state])["state"] == "released"
    ib.waitOnUpdate = update
    ib.now += timedelta(seconds=300)
    assert _run(p).status == "completed" and p.risk.read_state().trade_date == NEXT


def _rest(p):
    _call(p, 1, smoke=True)
    assert p.ib.writes[-1][1].totalQuantity == 1
    _working(p)
    p.runtime = replace(p.runtime, _working={})
    _tick(p, 301)
    assert _call(p, 0).cancel_calls == 1
    assert _call(p, 0).cancel_calls == 0 and len(p.risk.read_state().pending) == 1


@pytest.mark.parametrize("paper", [False, True])
@pytest.mark.parametrize("late", [False, True])
def test_smoke_fill_opens_ordinary_children_only_after_one_full_share(monkeypatch, paper, late):
    p = _pilot(monkeypatch, paper)
    _rest(p)
    if not late:
        _closed(p, status="ApiCancelled")
        _call(p, 0, settled=True)
        assert smoke_pending(p.risk.session) == 2
        _call(p, 1, smoke=True)
        assert p.ib.writes[-1][1].totalQuantity == 1
        assert any(key.endswith("/qld/smoke/2.json") for key in p.objects)
    _fill_buy(p)
    p.ib.executions[-1].execution.time = p.ib.now
    _call(p, 1)
    assert smoke_pending(p.risk.session) is None
    assert p.ib.writes[-1][1].totalQuantity == 3
    assert len(p.ib.cancels) == 1
    assert len(p.ib.writes) == (2 if late else 3)
    assert len({o.orderRef for _, o in p.ib.writes}) == len(p.ib.writes)


@pytest.mark.parametrize("paper", [False, True])
def test_smoke_limit_then_cutoff_request_then_day_roll(monkeypatch, paper):
    p = _pilot(monkeypatch, paper)
    p.runtime = replace(p.runtime, max_observation_gap=timedelta(hours=6))
    p.seed_baseline()
    _tick(p, 5 * 3600 + 30 * 60 - 4 * 301 - 1)
    for seq in range(1, 4):
        _rest(p)
        assert len(p.ib.cancels) == len(p.ib.writes) == seq
        _closed(p)
        _call(p, 0, settled=True)
        assert smoke_pending(p.risk.session) == seq + 1
    _call(p, 1, smoke=True)
    _working(p)
    _tick(p, 301)
    assert _run(p).reasons == ("PILOT_REQUOTE_LIMIT",)
    assert len(_requests(p)) == len(p.ib.cancels) == 3
    _tick(p, 1)
    assert _call(p, 0).cancel_calls == 1
    assert _call(p, 0).cancel_calls == 0
    assert len(_requests(p)) == len(p.ib.cancels) == len(p.ib.writes) == 4
    assert sum(json.loads(p.objects[k])["metadata"].get("end_of_day", False) for k in _requests(p)) == 1
    _closed(p)
    _call(p, 0, settled=True)
    _next(p)
    result = _run(p)
    assert result.status == "completed", result.reasons
    assert p.risk.read_state().trade_date == NEXT and smoke_pending(p.risk.session) == 5
    _tick(p, 300)
    _call(p, 1, smoke=True)
    assert any(key.endswith("/qld/smoke/5.json") for key in p.objects)


@pytest.mark.parametrize("paper", [False, True])
@pytest.mark.parametrize("fault", ["foreign", "rejected", "missing_request", "wrong_day"])
def test_unproven_smoke_cancel_stops_in_review(monkeypatch, paper, fault):
    p = _pilot(monkeypatch, paper)
    if fault == "foreign":
        _call(p, 1, smoke=True)
    else:
        _rest(p)
    _closed(p, status="Rejected" if fault == "rejected" else "Cancelled")
    _call(p, 0, settled=True)
    if fault == "missing_request":
        del p.objects[_requests(p)[0]]
    if fault == "wrong_day":
        key, = _requests(p)
        row = json.loads(p.objects[key])
        row["metadata"]["trade_date"] = NEXT.isoformat()
        p.objects[key] = json.dumps(row)
    assert _run(p).reasons == ("PILOT_SMOKE_REVIEW",)
    assert len(p.ib.writes) == 1 and not p.risk.read_state().pending


@pytest.mark.parametrize("fault", ["resolution", "inactive", "fraction", "unknown"])
@pytest.mark.parametrize("paper", [False, True])
def test_smoke_needs_a_resolved_terminal_zero(monkeypatch, fault, paper):
    p = _pilot(monkeypatch, paper)
    _rest(p)
    _closed(p)
    _call(p, 0, settled=True)
    session = p.risk.session
    journal = session.read_state()
    attempt, = journal["attempts"].values()
    if fault == "resolution":
        del attempt["pilot_resolution"]
    elif fault == "inactive":
        attempt["observation"]["status"] = "Inactive"
    elif fault == "fraction":
        attempt["filled_quantity"] = .5
    else:
        attempt["certainty"] = "UNKNOWN"
    monkeypatch.setattr(type(session), "read_state", lambda self: journal)
    with pytest.raises(SessionGuardRejected, match="PILOT_SMOKE_REVIEW"):
        smoke_pending(session)


@pytest.mark.parametrize("fault", ["intent_id", "limit_price", "quantity", "trade_date", "pilot_smoke_seq"])
@pytest.mark.parametrize("paper", [False, True])
def test_cancel_requires_the_bound_numbered_smoke_claim(monkeypatch, fault, paper):
    p = _pilot(monkeypatch, paper)
    _call(p, 1, smoke=True)
    _working(p)
    changes = dict(intent_id="a" * 64, limit_price=21., quantity=2, trade_date=NEXT.isoformat(), pilot_smoke_seq=2)
    for key in list(p.objects):
        if key.endswith("/qld/smoke.json") or ("/smoke/" in key and fault != "pilot_smoke_seq"):
            marker = json.loads(p.objects[key])
            marker["metadata"][fault] = changes[fault]
            p.objects[key] = json.dumps(marker)
    _tick(p, 301)
    _run(p)
    assert not _requests(p) and not p.ib.cancels
    assert len(p.ib.writes) == len(p.risk.read_state().pending) == 1


def _cancel_stop(monkeypatch, p, fault):
    check = _PilotCycle._check_cancel_stops

    def no_writer(self):
        raise AccountSubmissionError("writer unavailable")

    def stop(cycle):
        if fault == "control":
            p.control.update(halted=True, stop_revision=2)
        check(cycle)
        if fault == "writer":
            monkeypatch.setattr(PilotSession, "require_writer_authority", no_writer)
        if fault == "close":
            p.ib.now = cycle.market.market_close

    monkeypatch.setattr(_PilotCycle, "_check_cancel_stops", stop)


@pytest.mark.parametrize("paper", [False, True])
@pytest.mark.parametrize("fault", ["review", "evidence", "gap", "unrecorded", "halt", "control", "writer", "close"])
def test_loss_never_exempts_other_cancel_stops(monkeypatch, paper, fault):
    p = _pilot(monkeypatch, paper, held=2)
    _call(p, 1)
    _working(p)
    _tick(p, 301)
    _breach(p, "988", "-12")
    state = p.risk.read_state()
    if fault == "review":
        p.risk.record_observation_gap()
    elif fault == "evidence":
        p.ib.values["UnrealizedPnL"].value = "0"
    elif fault == "gap":
        _tick(p, 1201)
    elif fault == "unrecorded":
        _save(replace(state, blocked_days=(DAY,)))
    elif fault == "halt":
        p.halt.update(halted=True, reason="OWNER_HALT")
    else:
        _cancel_stop(monkeypatch, p, fault)
    receipt = _run(p)
    reasons = {
        "review": "PILOT_RECONCILIATION_REQUIRED", "gap": "PILOT_RECONCILIATION_REQUIRED",
        "evidence": "PILOT_LOSS_EVIDENCE_STOP", "unrecorded": "PILOT_BASELINE_OWNER_REVIEW_REQUIRED",
        "halt": "CENTRAL_HALT:OWNER_HALT", "close": "FUSE_SESSION_BLOCKED",
        "control": "PILOT_CONTROL_UNAVAILABLE" if paper else "PILOT_STOP_ACTIVE",
        "writer": "PILOT_WRITER_AUTHORITY_UNAVAILABLE",
    }
    assert receipt.status == "blocked" and reasons[fault] in receipt.reasons, receipt.reasons
    assert not _requests(p) and not p.ib.cancels and len(p.ib.writes) == 1
    after = p.risk.read_state()
    assert after.pending[0].attempt_id == state.pending[0].attempt_id
    if fault == "gap":
        assert after.last_gap_at
    if fault == "evidence":
        assert after.loss_evidence_stopped_at


@pytest.mark.parametrize("paper", [False, True])
def test_smoke_and_ordinary_child_share_the_daily_counter(monkeypatch, paper):
    p = _pilot(monkeypatch, paper)
    _rest(p)
    _fill_buy(p)
    p.ib.executions[-1].execution.time = p.ib.now
    for _ in range(2):
        _call(p, 1)
        _working(p)
        _tick(p, 301)
        assert _call(p, 0).cancel_calls == 1
        _closed(p)
        _call(p, 0, settled=True)
    _call(p, 1)
    _working(p)
    _tick(p, 301)
    assert _run(p).reasons == ("PILOT_REQUOTE_LIMIT",)
    assert len(_requests(p)) == len(p.ib.cancels) == 3
    assert len(p.ib.writes) == 4 and len(p.risk.read_state().pending) == 1
