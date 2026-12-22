"""Refusal proofs, late portfolio changes and reservation limits in both execution modes."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
import json
from unittest.mock import Mock

from ib_insync import Position, Stock
import pytest
from quant_platform_kit.common._pilot_observation_marker import not_submitted
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardRejected

from interactive_brokers_platform.application import v2_pilot_live_factory as factory
from interactive_brokers_platform.application.v2_pilot_plan import V2Weights, build_pilot_planner
from interactive_brokers_platform.application.v2_pilot_run_lease import PilotSession
from tests.pilot_live_support import Harness
from tests.test_v2_pilot_inputs import _run
from tests.test_v2_pilot_per_call import _call, _claims, _configure, _fill_buy, _three_symbols
from tests.test_v2_pilot_requote import _closed, _tick, _working


def _at_permit(monkeypatch, action):
    control = factory._PilotCycle.control

    def permit(cycle):
        result = control(cycle)
        if cycle.batch:
            action()
        return result

    monkeypatch.setattr(factory._PilotCycle, "control", permit)


@pytest.mark.parametrize("paper", [True, False])
@pytest.mark.parametrize("marker", ["account", "symbol", "child"])
@pytest.mark.parametrize("fault", ["different", "unreadable"])
def test_unverified_marker_conflict_never_grants(monkeypatch, paper, marker, fault):
    p = Harness(monkeypatch, paper=paper, smoke_complete=marker == "child")
    _configure(p, {"QLD": .1})
    suffix = dict(account=f"/smoke/{p.risk.session.account_root}.json", symbol="/qld/smoke.json", child="/qld/1.json")
    create, read = p.objects.create_text, p.objects.read_text
    reads = []

    def conflict(key, value, content_type):
        if not key.endswith(suffix[marker]):
            return create(key, value, content_type)
        row = json.loads(value)
        if fault == "different":
            row["metadata"]["intent_id"] = "other"
        assert create(key, json.dumps(row), content_type)
        return False

    def read_back(key):
        if key.endswith(suffix[marker]):
            reads.append(key)
            if fault == "unreadable":
                raise TimeoutError
        return read(key)

    monkeypatch.setattr(p.objects, "create_text", conflict)
    monkeypatch.setattr(p.objects, "read_text", read_back)
    receipt = _run(p, paper)
    reason = "PILOT_SMOKE_REVIEW" if marker == "account" else "PILOT_EXECUTION_CLAIM_DENIED"
    assert receipt.reasons == (reason,) and len(reads) == 1
    assert not p.ib.writes and not p.risk.session.read_state()["attempts"]
    [orphan] = p.risk.read_state().pending
    assert orphan.attempt_id is None


@pytest.mark.parametrize("paper", [True, False])
@pytest.mark.parametrize("cancelled", [True, False])
def test_stored_child_intent_cannot_prove_contact_for_another_allocation(monkeypatch, paper, cancelled):
    p = Harness(monkeypatch, paper=paper, smoke_complete=True)
    p.runtime = replace(p.runtime, max_observation_gap=timedelta(seconds=420))
    _configure(p, {"QLD": .15})
    _call(p, 1)
    assert p.ib.writes[0][1].totalQuantity == 2
    if cancelled:
        _working(p)
        _tick(p, 301)
        assert _call(p, 0).alerts == ("PILOT_REQUOTE_PENDING",)
        _closed(p)
    else:
        _fill_buy(p)
    original = p.runtime.plan
    weights = {"QLD": .2}
    p.runtime = replace(p.runtime, plan=build_pilot_planner(lambda *_: V2Weights(weights, weights, True, ())))
    _call(p, 0, settled=True)
    _call(p, 0)
    assert len(_claims(p)) == len(p.ib.writes) == 1
    p.runtime = replace(p.runtime, plan=original)
    _call(p, 1)
    assert p.ib.writes[-1][1].totalQuantity == (2 if cancelled else 1)


@pytest.mark.parametrize("paper", [True, False])
@pytest.mark.parametrize("smoke", [True, False])
def test_oldest_second_book_must_have_half_its_lifetime_left(monkeypatch, paper, smoke):
    p = _three_symbols(monkeypatch, paper=paper)
    if not smoke:
        _call(p, 1, smoke=True)
        _fill_buy(p)
    claims = _claims(p)
    attempts = set(p.risk.session.read_state()["attempts"])
    age = timedelta(seconds=5, microseconds=1)

    def capture(runtime, limits, live=None):
        def read(symbol):
            # Age only an unselected book, only in the authorizing capture.
            stamp = p.ib.now - age if live and symbol == "QNDX" else p.ib.now
            return replace(p.quote, symbol=symbol, event_time=stamp)
        return nullcontext(read)

    monkeypatch.setattr(factory.PilotRuntime, "open_quotes", capture)
    receipt = _run(p, paper)
    assert receipt.status == "blocked" and receipt.reasons == ("PILOT_QUOTE_TIME",)
    assert receipt.evidence.reserved == receipt.evidence.place_calls == 0
    assert _claims(p) == claims and not p.risk.read_state().pending
    assert set(p.risk.session.read_state()["attempts"]) == attempts
    age = timedelta(seconds=5)
    _call(p, 1, smoke=smoke)


@pytest.mark.parametrize("paper", [True, False])
def test_smoke_21_requires_twenty_exact_non_submissions(monkeypatch, paper):
    p = _three_symbols(monkeypatch, paper=paper)
    with monkeypatch.context() as patch:
        patch.setattr(PilotReservationGuard, "require_bound", Mock(side_effect=PilotCapRejected("STATE_CONFLICT")))
        for _ in range(20):
            receipt = _run(p, paper)
            assert receipt.reasons == ("STATE_CONFLICT",)
    attempts = p.risk.session.read_state()["attempts"]
    assert len(attempts) == 20 and all(map(not_submitted, attempts.values()))
    claims = _claims(p)
    assert len(claims) == 40 and not p.ib.writes and not p.risk.read_state().pending
    last = receipt.evidence.orders[0].attempt_id
    read = PilotSession.read_state

    def ambiguous(session):
        journal = read(session)
        journal["attempts"][last]["observation"]["broker_order_id"] = "unverified"
        return journal

    with monkeypatch.context() as patch:
        patch.setattr(PilotSession, "read_state", ambiguous)
        assert _run(p, paper).reasons == ("PILOT_SMOKE_REVIEW",)
        assert _claims(p) == claims and not p.ib.writes and not p.risk.read_state().pending
    _call(p, 1, smoke=True)
    assert any(key.endswith("/gldm/smoke/21.json") for key in _claims(p))
    assert any(key.endswith(f"/smoke/{p.risk.session.account_root}/21.json") for key in _claims(p))


def _refuse_before_send(monkeypatch, p, paper, fault):
    before, markers = len(p.ib.writes), _claims(p)
    with monkeypatch.context() as patch:
        if fault == "heartbeat":
            patch.setattr(p, "heartbeats", [])
        elif fault == "stale":
            bound = PilotReservationGuard.require_bound

            def slow(guard, **kwargs):
                p.ib.now += timedelta(seconds=11)
                return bound(guard, **kwargs)

            patch.setattr(PilotReservationGuard, "require_bound", slow)
        else:
            _at_permit(patch, lambda: setattr(p, "quote", replace(p.quote, bid=49.80)))
        result = _run(p, paper)
    assert result.status == "blocked" and len(p.ib.writes) == before
    assert not p.risk.read_state().pending and not p.risk.read_state().review_required
    if fault == "heartbeat":
        assert _claims(p) == markers and result.evidence.reserved == 0
    else:
        expected = "PILOT_QUOTE_INVALID" if fault == "stale" else "PILOT_QUOTE_SPREAD"
        assert result.reasons == (expected,)
        attempt = p.risk.session.read_state()["attempts"][result.evidence.orders[0].attempt_id]
        assert not_submitted(attempt)


@pytest.mark.parametrize("paper", [True, False])
@pytest.mark.parametrize("fault", ["heartbeat", "stale", "permit"])
@pytest.mark.parametrize("smoke", [True, False])
def test_not_sent_retry_without_increasing_frozen_delta(monkeypatch, paper, fault, smoke):
    p = Harness(monkeypatch, paper=paper)
    _configure(p, {"QLD": .15})
    if not smoke:
        _call(p, 1, smoke=True)
        _fill_buy(p)
    before = len(p.ib.writes)
    _refuse_before_send(monkeypatch, p, paper, fault)
    _tick(p, 1)
    price = 50 if smoke or fault == "heartbeat" else 30
    p.quote = replace(p.quote, ask=price, bid=price - .01)
    _call(p, 1, smoke=smoke)
    assert p.ib.writes[-1][1].totalQuantity == (1 if smoke else 2)
    if fault != "heartbeat":
        suffix = "/qld/smoke/2.json" if smoke else "/qld/2.json"
        assert any(key.endswith(suffix) for key in _claims(p))
        if smoke:
            assert any(key.endswith(f"/smoke/{p.risk.session.account_root}/2.json") for key in _claims(p))
        else:
            first = next(key for key in _claims(p) if key.endswith("/qld/1.json"))
            assert json.loads(p.objects[first])["metadata"]["total"] == 2
    _fill_buy(p)
    p.ib.values["SettledCash"].value = "0"
    _call(p, 0)
    assert len(p.ib.writes) == before + 1 and not p.risk.read_state().pending


@pytest.mark.parametrize("paper", [True, False])
@pytest.mark.parametrize("outcome", ["Rejected", "Cancelled", "guard_after_place", "timeout"])
def test_smoke_broker_contact_never_advances(monkeypatch, paper, outcome):
    p = _three_symbols(monkeypatch, paper=paper)
    place = p.ib.placeOrder

    def submit(*args):
        trade = place(*args)
        if outcome == "guard_after_place":
            raise SessionGuardRejected("late")
        if outcome == "timeout":
            raise TimeoutError
        trade.orderStatus.status = outcome
        return trade

    p.ib.placeOrder = submit
    assert _run(p, paper).status == "unknown"
    [attempt] = p.risk.session.read_state()["attempts"].values()
    assert not not_submitted(attempt)
    if outcome in ("Rejected", "Cancelled"):
        assert attempt["observation"]["broker_order_id"]
        _call(p, 0, settled=True)
        assert _run(p, paper).reasons == ("PILOT_SMOKE_REVIEW",)
    else:
        assert attempt["certainty"] == "UNKNOWN"
        assert "PILOT_RECONCILIATION_REQUIRED" in _run(p, paper).reasons
        assert p.risk.read_state().pending
    assert len(_claims(p)) == 2 and len(p.ib.writes) == 1


@pytest.mark.parametrize("paper", [True, False])
@pytest.mark.parametrize("stage", [2, 3])
def test_unreported_after_recap_never_sleeps(monkeypatch, paper, stage):
    pilot = _three_symbols(monkeypatch, paper=paper)
    read, seen = factory.collect_pilot_facts, []

    def collect(**kwargs):
        snapshot = read(**kwargs)
        seen.append(snapshot)
        return replace(snapshot, unreported=("missing",)) if len(seen) == stage else snapshot

    monkeypatch.setattr(factory, "collect_pilot_facts", collect)
    sleep = Mock()
    pilot.runtime = replace(pilot.runtime, sleep=sleep)
    receipt = _run(pilot, paper)
    assert receipt.reasons == ("PILOT_FACTS_INCOMPLETE",)
    assert receipt.evidence.reserved == int(stage == 3)
    assert not pilot.ib.writes and not pilot.risk.read_state().pending
    assert len(seen) == stage
    sleep.assert_not_called()


@pytest.mark.parametrize("paper", [True, False])
def test_early_recap_exit_holds_loss_before_planning(monkeypatch, paper):
    p = _three_symbols(monkeypatch, paper=paper)
    plan = p.runtime.plan
    seen = []

    def changed(*args):
        seen.append(1)
        if len(seen) == 1:
            p.ib.values["NetLiquidation"].value = "940"
            p.ib.values["UnrealizedPnL"].value = "-60"
            return plan(*args)
        assert p.risk.read_state().max_loss_latched_at
        return replace(p.plan, orders=(), reason_codes=("PILOT_SIGNAL_CHANGED",))

    p.runtime = replace(p.runtime, plan=changed)
    assert _run(p, paper).reasons == ("PILOT_SIGNAL_CHANGED",)
    assert not _claims(p) and not p.ib.writes and p.risk.read_state().daily_latched_at


@pytest.mark.parametrize("paper", [True, False])
def test_reprice_held_capital_uses_higher_of_each_cost_and_latest_ask(monkeypatch, paper):
    p = _three_symbols(monkeypatch, paper=paper)
    weights = dict(GLD=.1, QLD=.105, QQQ=.1)
    p.runtime = replace(p.runtime, plan=build_pilot_planner(lambda *_: V2Weights(weights, weights, True, ())))
    p.ib.positions = [Position(p.ns.account_id, Stock(s, "SMART", "USD"), 2, cost)
                      for s, cost in (("GLDM", 425), ("QLD", 49))]
    p.seed_baseline(positions={"GLDM": 2, "QLD": 2})
    asks = {}
    _at_permit(monkeypatch, lambda: asks.update(QLD=50.01))

    def quote(s):
        return replace(p.quote, symbol=s, ask=asks.get(s, 50))

    monkeypatch.setattr(factory.PilotRuntime, "open_quotes", lambda *_: nullcontext(quote))
    result = _run(p, paper)
    assert result.reasons == ("PILOT_CAP_LIMIT",)
    assert result.evidence.decision.final.capital_usd.value == "1000.02"
    assert not p.ib.writes and not p.risk.read_state().pending


@pytest.mark.parametrize("paper", [True, False])
def test_rising_sell_holds_loss_without_binding_changed_quote(monkeypatch, paper):
    p = Harness(monkeypatch, paper=paper, smoke_complete=True)
    p.initialize()
    p.ib.positions = [Position(p.ns.account_id, Stock("QLD", "SMART", "USD"), 4, 50)]
    p.seed_baseline(positions={"QLD": 4})
    p.plan = replace(p.plan, orders=(replace(p.order, side="sell", limit_price=49.99),))
    bound, seen = PilotReservationGuard.require_bound, []

    def check(guard, **kwargs):
        seen.append(kwargs["facts"].exposure.quotes["QLD"].ask)
        return bound(guard, **kwargs)

    def rise():
        p.quote = replace(p.quote, bid=50., ask=50.01)
        p.ib.values["NetLiquidation"].value = "970"
        p.ib.values["RealizedPnL"].value = "-30"

    p.ib.on_qualify = rise
    monkeypatch.setattr(PilotReservationGuard, "require_bound", check)
    result = _run(p, paper)
    assert result.reasons == ("PILOT_RESERVATION_EXCEEDED",) and seen == [50]
    state = p.risk.read_state()
    assert state.daily_latched_at and not state.review_required and not state.last_gap_at
    assert not state.pending and not p.ib.writes


@pytest.mark.parametrize("paper", [True, False])
@pytest.mark.parametrize("change", ["age", "deviation", "quantity", "side", "first", "frozen", "lookup"])
def test_final_decision_refuses_changed_order(monkeypatch, paper, change):
    p = Harness(monkeypatch, paper=paper, smoke_complete=True)
    p.initialize()

    def change_after_read():
        if change == "age":
            p.quote = replace(p.quote, event_time=p.ib.now - timedelta(seconds=11))
        elif change == "deviation":
            p.quote = replace(p.quote, bid=49.49, ask=49.50)
        elif change == "quantity":
            p.quote = replace(p.quote, bid=50., ask=50.01)
        elif change == "frozen":
            p.plan = replace(p.plan, frozen_targets={})
        elif change == "lookup":
            return
        else:
            item = replace(p.order, side="sell") if change == "side" else replace(p.order, symbol="SHY")
            p.plan = replace(p.plan, orders=(item,))

    if change == "lookup":
        def miss(*args):
            if p.ib.qualified:
                args[-1]("SHY", "buy", p.plan.targets)
            return p.plan
        p.runtime = replace(p.runtime, plan=miss)
    _at_permit(monkeypatch, change_after_read)
    result = _run(p, paper)
    expected = dict(age="PILOT_QUOTE_TIME", deviation="PILOT_LIMIT_DEVIATION", quantity="PILOT_TARGET_MISMATCH")
    assert result.reasons == (expected.get(change, "PILOT_QUOTE_CHANGED"),)
    assert not p.ib.writes and not p.risk.read_state().pending
    [attempt] = p.risk.session.read_state()["attempts"].values()
    assert not_submitted(attempt)


@pytest.mark.parametrize("paper", [True, False])
def test_commission_wait_reopens_market_then_settles_and_trades(monkeypatch, paper):
    p = _three_symbols(monkeypatch, paper=paper)
    _call(p, 1, smoke=True)
    _fill_buy(p)
    [execution] = p.ib.executions
    report = execution.commissionReport
    execution.commissionReport = Mock(execId="")
    opens, sleeps = [], []

    def capture(runtime, limits, live=None):
        opens.append((p.ib.now, live))
        event = replace(p.quote, event_time=p.ib.now)
        return nullcontext(lambda s: replace(event, symbol=s))

    def sleep(seconds):
        assert not execution.commissionReport.execId
        sleeps.append(seconds)
        p.ib.now += timedelta(seconds=seconds)
        execution.commissionReport = report

    monkeypatch.setattr(factory.PilotRuntime, "open_quotes", capture)
    p.runtime = replace(p.runtime, sleep=sleep)
    evidence = _call(p, 1)
    assert len(evidence.settlements) == 1 and sleeps == [30]
    assert len(opens) == 3 and opens[1][0] - opens[0][0] == timedelta(seconds=30)
    assert opens[0][1] is None and opens[1][1] == () and opens[2][1][0] == "GLDM"
    assert not p.risk.read_state().review_required


@pytest.mark.parametrize("paper", [True, False])
@pytest.mark.parametrize("smoke", [True, False])
@pytest.mark.parametrize("field", ["attempt_id", "owner_id", "profile", "intent_id", "order_sha256", "quantity"])
def test_refusal_requires_complete_identity(monkeypatch, paper, smoke, field):
    p = Harness(monkeypatch, paper=paper, smoke_complete=not smoke)
    _configure(p, {"QLD": .1})
    with monkeypatch.context() as patch:
        _at_permit(patch, lambda: setattr(p, "quote", replace(p.quote, bid=49.80)))
        assert _run(p, paper).reasons == ("PILOT_QUOTE_SPREAD",)
    p.quote = replace(p.quote, bid=49.99)
    read = PilotSession.read_state

    def wrong(session):
        journal = read(session)
        [attempt] = journal["attempts"].values()
        assert not_submitted(attempt)
        attempt[field] = 3 if field == "quantity" else "other"
        return journal

    monkeypatch.setattr(PilotSession, "read_state", wrong)
    claims = _claims(p)
    result = _run(p, paper)
    assert not p.ib.writes and _claims(p) == claims
    if smoke:
        assert result.reasons == ("PILOT_SMOKE_REVIEW",)
    else:
        assert result.status == "completed" and result.evidence.submitted == 0
