"""Consecutive scheduler calls against the pilot journal and synthetic IB books."""

from dataclasses import replace
from decimal import Decimal
import json

import pytest
from ib_insync import OrderStatus, Position, Trade

from interactive_brokers_platform.application.v2_pilot_order_keys import order_key_reader
from interactive_brokers_platform.application.v2_pilot_plan import V2Weights, build_pilot_planner
from interactive_brokers_platform.entrypoints.v2_pilot_live import run_pilot_live
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests.pilot_live_support import Harness
from tests.test_v2_pilot_facts import DAY, fill


def _configure(pilot, weights):
    plan = build_pilot_planner(lambda *_: V2Weights(weights, weights, True, ()))
    pilot.runtime = replace(pilot.runtime, plan=plan, read_order_keys=order_key_reader(
        pilot.runtime, pilot.ib, pilot.runtime.now,
    ))
    place = pilot.ib.placeOrder

    def accept(contract, order):
        trade = place(contract, order)
        order.orderId += len(pilot.ib.writes) - 1
        order.permId = 14 + order.orderId
        return trade

    pilot.ib.placeOrder = accept
    pilot.initialize()


def _call(pilot, submissions, *, smoke=False, settled=False):
    before = len(pilot.ib.writes)
    entry = run_pilot_live if pilot.runtime.guard.mode == "pilot_live" else run_pilot_rehearsal
    receipt = entry(signal_date=DAY, runtime=pilot.runtime)
    assert receipt.status == "completed", receipt.reasons
    assert receipt.evidence is not None
    assert len(pilot.ib.writes) - before == receipt.evidence.submitted == submissions
    assert receipt.evidence.smoke is smoke
    if settled:
        assert receipt.evidence.reconciliation.orders == "settled"
        assert not pilot.risk.read_state().pending
    return receipt.evidence


def _fill_buy(pilot):
    ib = pilot.ib
    contract, order = ib.writes[-1]
    assert order.action == "BUY"
    for _ in range(order.totalQuantity):
        row = fill(f"fill-{len(ib.executions)}", fee=0)
        row.contract = contract
        ex = row.execution
        ex.acctNumber, ex.orderRef, ex.permId, ex.orderId = order.account, order.orderRef, order.permId, order.orderId
        ib.executions.append(row)
    ib.active = []
    held = sum(row.contract.symbol == contract.symbol for row in ib.executions)
    ib.positions = [p for p in ib.positions if p.contract.symbol != contract.symbol]
    ib.positions.append(Position(order.account, contract, held, 50))
    cash = 1000 - 50 * len(ib.executions)
    ib.values["TotalCashValue"].value = str(cash)
    ib.values["SettledCash"].value = str(cash - 10)


def _three_symbols(monkeypatch):
    pilot = Harness(monkeypatch)
    name = "pilot-execution-limits.v1"
    limits = json.loads(pilot.docs[name])
    for symbol, signal, pin in (("QNDX", "QQQ", 124), ("GLDM", "GLD", 125)):
        limits["allowed_symbols"].append(symbol)
        limits["max_position_usd_by_symbol"][symbol] = "300"
        limits["nominal_caps"][symbol] = 0.3
        limits["product_leverage_factors"][symbol] = 1
        limits["execution_universe"][symbol] = dict(signal_symbol=signal, con_id=pin, primary_exchange="TEST")
    limits["max_positions"] = 3
    pilot.docs[name] = json.dumps(limits)
    _configure(pilot, dict.fromkeys(("GLD", "QLD", "QQQ"), 0.1))
    return pilot


def test_three_symbols_one_submission_per_call_across_restart(monkeypatch):
    pilot = _three_symbols(monkeypatch)
    expected = [("GLDM", 1), ("GLDM", 1), ("QLD", 2), ("QNDX", 2)]
    for index, (symbol, size) in enumerate(expected):
        _call(pilot, 1, smoke=index == 0)
        contract, order = pilot.ib.writes[-1]
        assert (contract.symbol, order.totalQuantity) == (symbol, size)
        _fill_buy(pilot)
        pilot.runtime = replace(pilot.runtime, _working={})
        _call(pilot, 0, settled=True)
    _call(pilot, 0)
    assert pilot.risk.read_state().filled_turnover_usd == 300


@pytest.mark.parametrize("paper", [False, True])
def test_one_share_smoke_then_equal_remainder(monkeypatch, paper):
    pilot = Harness(monkeypatch, paper=paper)
    _configure(pilot, {"QLD": 0.1})
    first = _call(pilot, 1, smoke=True)
    [(contract, order)] = pilot.ib.writes
    assert (contract.symbol, order.action, order.totalQuantity, order.lmtPrice) == ("QLD", "BUY", 1, 50)
    _fill_buy(pilot)
    _call(pilot, 0, settled=True)
    assert pilot.risk.read_state().filled_turnover_usd == 50
    second = _call(pilot, 1)
    assert pilot.ib.writes[-1][1].totalQuantity == 1
    attempts = pilot.risk.session.read_state()["attempts"]
    smoke, ordinary = (attempts[e.orders[0].attempt_id] for e in (first, second))
    assert smoke["intent_id"] != ordinary["intent_id"]
    assert smoke["order_sha256"] != ordinary["order_sha256"]
    _fill_buy(pilot)
    _call(pilot, 0, settled=True)
    _call(pilot, 0)


def test_working_smoke_blocks_the_next_order_until_settlement(monkeypatch):
    pilot = _three_symbols(monkeypatch)
    _call(pilot, 1, smoke=True)
    [(contract, order)] = pilot.ib.writes
    pilot.ib.active = [Trade(contract, order, OrderStatus(status="Submitted", filled=0, remaining=1))]
    receipt = pilot.run()
    assert receipt.status == "blocked" and receipt.reasons == ("PILOT_WORKING_ORDER_OPEN",)
    assert len(pilot.ib.writes) == 1 and len(pilot.risk.read_state().pending) == 1
    _fill_buy(pilot)
    _call(pilot, 0, settled=True)
    _call(pilot, 1)


def _terminal(pilot, status):
    place = pilot.ib.placeOrder

    def terminal(contract, order):
        trade = place(contract, order)
        trade.orderStatus.status = status
        return trade

    pilot.ib.placeOrder = terminal
    receipt = pilot.run()
    pilot.ib.placeOrder = place
    assert receipt.status == "unknown"
    assert receipt.reasons == ("PILOT_BROKER_ORDER_TERMINAL", "PILOT_RECONCILIATION_REQUIRED")
    assert receipt.evidence is not None
    assert receipt.evidence.orders[0].outcome == status
    _call(pilot, 0, settled=True)
    return receipt.evidence


@pytest.mark.parametrize("status", ["Cancelled", "Rejected"])
def test_ordinary_marker_skips_unfilled_symbol_after_restart(monkeypatch, status):
    pilot = _three_symbols(monkeypatch)
    _call(pilot, 1, smoke=True)
    _fill_buy(pilot)
    _call(pilot, 0, settled=True)
    assert not _terminal(pilot, status).smoke
    pilot.runtime = replace(pilot.runtime, _working={})
    _call(pilot, 1)
    assert [c.symbol for c, _ in pilot.ib.writes] == ["GLDM", "GLDM", "QLD"]


def _claims(pilot):
    return [key for key in pilot.objects if "/smoke/" in key or "/execution_markers/v1/ibkr/" in key]


def test_first_sell_claims_nothing(monkeypatch):
    from ib_insync import Stock

    pilot = Harness(monkeypatch)
    pilot.initialize()
    pilot.ib.positions = [Position(pilot.ns.account_id, Stock("QLD", "SMART", "USD"), 4, 50)]
    pilot.seed_baseline(positions={"QLD": 4})
    pilot.plan = replace(pilot.plan, orders=(replace(pilot.order, side="sell", limit_price=49.99),))
    receipt = pilot.run()
    assert receipt.status == "blocked" and receipt.reasons == ("PILOT_SMOKE_REVIEW",)
    assert not _claims(pilot) and not pilot.ib.writes and not pilot.risk.read_state().pending


def test_cancelled_smoke_requires_review_after_settlement(monkeypatch):
    pilot = _three_symbols(monkeypatch)
    assert _terminal(pilot, "Cancelled").smoke
    claims = _claims(pilot)
    assert len(claims) == 2
    assert pilot.run().reasons == ("PILOT_SMOKE_REVIEW",)
    assert _claims(pilot) == claims and len(pilot.ib.writes) == 1


@pytest.mark.parametrize("fault", ["halt", "final", "marker"])
def test_smoke_claim_precedes_symbol_claim_and_pre_submit_refusal(monkeypatch, fault):
    from tests.test_v2_pre_submit_guard import _clear_marker

    pilot = Harness(monkeypatch)
    pilot.initialize()
    create = pilot.objects.create_text
    writes = []

    def record(key, value, content_type):
        if "/smoke/" in key or "/execution_markers/v1/ibkr/" in key:
            writes.append(key)
            if fault == "marker" and key.endswith("/qld/smoke.json"):
                return False
        return create(key, value, content_type)

    monkeypatch.setattr(pilot.objects, "create_text", record)
    if fault == "halt":
        pilot.halt = {}
    if fault == "final":
        pilot.ib.on_qualify = lambda: pilot.control.update(stop_revision=2)
    receipt = pilot.run()
    assert receipt.status == "blocked"
    if fault == "marker":
        assert receipt.reasons == ("PILOT_EXECUTION_CLAIM_DENIED",)
    if fault == "final":
        assert receipt.evidence and receipt.evidence.rejected == 1 and not receipt.evidence.smoke
    account, symbol = writes
    assert account.endswith(f"/smoke/{pilot.risk.session.account_root}.json")
    assert symbol.endswith(f"/{DAY}/{DAY}/no-contract/qld/smoke.json")
    pilot.halt = _clear_marker()
    assert pilot.run().reasons == ("PILOT_SMOKE_REVIEW",)
    assert len(writes) == 2 and not pilot.ib.writes and not pilot.risk.read_state().pending


def test_claim_and_proof_survive_day_roll(monkeypatch):
    from tests.test_v2_pilot_day_roll import _harness, _next, _report, _trade
    from tests.test_v2_pre_submit_guard import _clear_marker, _healthy_observations

    pilot = _harness(monkeypatch)
    _configure(pilot, {"QLD": 0.15})
    first = _call(pilot, 1, smoke=True)
    account, marker = _claims(pilot)
    assert marker.endswith("/qld/smoke.json")
    claim = json.loads(pilot.objects[account])["metadata"]
    assert claim == dict(
        schema_version="pilot-smoke-claim.v1", signal_date=str(DAY), trade_date=str(DAY), symbol="QLD",
        side="buy", quantity=1, limit_price=50, intent_id=first.cycle_id, created_at=pilot.ib.now.isoformat(),
    )
    _fill_buy(pilot)
    _call(pilot, 0, settled=True)
    _next(pilot, _report(pilot, shares=1, cash="950", trades=_trade(pilot, "fill-0")))
    pilot.halt = _clear_marker(pilot.ib.now)
    pilot.heartbeats = _healthy_observations(pilot.ib.now)
    roll = pilot.run()
    assert roll.status == "completed" and len(pilot.ib.writes) == 1, roll.reasons
    _call(pilot, 1)
    assert pilot.ib.writes[-1][1].totalQuantity == 2
    assert pilot.objects.versions[account] == 1
    assert [key for key in _claims(pilot) if "/smoke/" in key] == [account]


def test_loss_lock_between_calls_allows_only_a_reducing_sell(monkeypatch):
    from ib_insync import Stock

    pilot = _three_symbols(monkeypatch)
    pilot.ib.positions = [Position(pilot.ns.account_id, Stock("QLD", "SMART", "USD"), 2, 50)]
    pilot.seed_baseline(positions={"QLD": 2})
    _call(pilot, 1, smoke=True)
    _fill_buy(pilot)
    _call(pilot, 0, settled=True)
    pilot.ib.values["NetLiquidation"].value = "970"
    pilot.ib.values["UnrealizedPnL"].value = "-30"
    _terminal(pilot, "Cancelled")
    assert pilot.risk.read_state().daily_latched_at
    receipt = pilot.run()
    assert receipt.status == "blocked" and "PILOT_DAILY_LOSS_LATCHED" in receipt.reasons
    assert [(c.symbol, o.action, o.totalQuantity) for c, o in pilot.ib.writes] == [
        ("GLDM", "BUY", 1), ("QLD", "SELL", 1),
    ]


def test_filled_attempt_with_a_different_intent_cannot_prove_smoke(monkeypatch):
    pilot = _three_symbols(monkeypatch)
    _call(pilot, 1, smoke=True)
    _fill_buy(pilot)
    _call(pilot, 0, settled=True)
    account, _ = _claims(pilot)
    claim = json.loads(pilot.objects[account])
    claim["metadata"]["intent_id"] = "a" * 64
    pilot.objects[account] = json.dumps(claim)
    assert pilot.run().reasons == ("PILOT_SMOKE_REVIEW",)
    assert len(_claims(pilot)) == 2 and len(pilot.ib.writes) == 1


@pytest.mark.parametrize("bound", [False, True])
def test_smoke_needs_room_for_one_share_on_both_checks(monkeypatch, bound):
    pilot = Harness(monkeypatch)
    pilot.initialize()
    weights = {"QLD": Decimal("0.05" if bound else "0.01")}
    pilot.plan = replace(pilot.plan, frozen_targets=weights, targets=weights)
    pilot.ib.on_qualify = lambda: setattr(pilot, "quote", replace(pilot.quote, ask=50.01))
    receipt = pilot.run()
    assert receipt.reasons == ("PILOT_TARGET_MISMATCH",)
    assert bool(_claims(pilot)) is bound
    assert not pilot.ib.writes and not pilot.risk.read_state().pending


def test_metadata_alone_cannot_shrink_an_ordinary_order(monkeypatch):
    pilot = Harness(monkeypatch, smoke_complete=True)
    pilot.initialize()
    order = replace(pilot.order, quantity=1, metadata={"pilot_smoke": True})
    pilot.plan = replace(pilot.plan, orders=(order,))
    assert pilot.run().reasons == ("PILOT_TARGET_MISMATCH",)
    assert not _claims(pilot) and not pilot.ib.writes


def test_pre_v3_day_claim_blocks_execution(monkeypatch):
    from interactive_brokers_platform.application import v2_pilot_live_factory as factory

    pilot = _three_symbols(monkeypatch)
    seen = {}
    prefix = factory._PilotCycle._marker_prefix
    has = factory.PilotJournalStore.has_marker

    def record(self, signal_date):
        seen["prefix"] = prefix(self, signal_date)
        return seen["prefix"]

    monkeypatch.setattr(factory._PilotCycle, "_marker_prefix", record)
    monkeypatch.setattr(factory.PilotJournalStore, "has_marker", lambda self, key: key == seen.get("prefix") or has(self, key))
    receipt = run_pilot_live(signal_date=DAY, runtime=pilot.runtime)
    assert receipt.status == "blocked" and receipt.reasons == ("PILOT_EXECUTION_CLAIM_DENIED",)
    assert not pilot.ib.writes and not _claims(pilot)


def test_order_history_without_smoke_claim_requires_review(monkeypatch):
    pilot = _three_symbols(monkeypatch)
    _call(pilot, 1, smoke=True)
    _fill_buy(pilot)
    pilot.runtime = replace(pilot.runtime, _working={})
    _call(pilot, 0, settled=True)
    root = pilot.risk.session.account_root
    [account] = [key for key in pilot.objects if key.endswith(f"/smoke/{root}.json")]
    del pilot.objects[account]
    receipt = run_pilot_live(signal_date=DAY, runtime=pilot.runtime)
    assert receipt.status == "blocked" and receipt.reasons == ("PILOT_SMOKE_REVIEW",)
    assert len(pilot.ib.writes) == 1


def test_marker_scan_stops_at_first_unclaimed_symbol(monkeypatch):
    from interactive_brokers_platform.application import v2_pilot_live_factory as factory

    pilot = _three_symbols(monkeypatch)
    keys = []
    has = factory.PilotJournalStore.has_marker
    monkeypatch.setattr(factory.PilotJournalStore, "has_marker", lambda self, key: keys.append(key) or has(self, key))
    _call(pilot, 1, smoke=True)
    assert [key for key in keys if key.endswith("/1")] == [key for key in keys if key.endswith("/GLDM/1")]
    assert len([key for key in keys if key.endswith("/1")]) == 1
