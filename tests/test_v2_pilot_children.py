"""Offline child orders across pilot calls with the account journal and synthetic IB fills."""

from dataclasses import replace
import json

from ib_insync import OrderStatus, Trade
import pytest

from tests.pilot_live_support import Harness
from tests.test_v2_pilot_per_call import _call, _configure, _fill_buy, _terminal


def _price(pilot, ask):
    pilot.quote = replace(pilot.quote, bid=round(ask - 0.01, 2), ask=ask, trade_price=ask)


def _pilot(monkeypatch, *, smoke=False, cap=100, other=False):
    pilot = Harness(monkeypatch, smoke_complete=not smoke)
    name = "pilot-execution-limits.v1"
    limits = json.loads(pilot.docs[name])
    limits.update(max_order_notional_usd=str(cap), max_daily_turnover_usd="500")
    limits["max_position_usd_by_symbol"]["QLD"] = "400"
    limits["nominal_caps"]["QLD"] = 0.4
    weights = {"QLD": 0.3}
    if other:
        limits["allowed_symbols"].append("QNDX")
        limits["max_position_usd_by_symbol"]["QNDX"] = "300"
        limits["nominal_caps"]["QNDX"] = 0.3
        limits["product_leverage_factors"]["QNDX"] = 1
        limits["execution_universe"]["QNDX"] = dict(signal_symbol="QQQ", con_id=124, primary_exchange="TEST")
        limits["max_positions"] = 2
        weights["QQQ"] = 0.1
    pilot.docs[name] = json.dumps(limits)
    _price(pilot, 10)
    _configure(pilot, weights)
    return pilot


def _marker(pilot, seq):
    return next(key for key in pilot.objects if key.endswith(f"/qld/{seq}.json"))


@pytest.mark.parametrize("smoke", [False, True])
def test_three_children_with_distinct_digests_and_one_grant_per_call(monkeypatch, smoke):
    pilot = _pilot(monkeypatch, smoke=smoke)
    if smoke:
        _call(pilot, 1, smoke=True)
        _fill_buy(pilot)
    for seq, quantity in enumerate([10, 10, 9 if smoke else 10], 1):
        _call(pilot, 1)
        assert pilot.ib.writes[-1][1].totalQuantity == quantity
        assert pilot.objects.versions[_marker(pilot, seq)] == 1
        _fill_buy(pilot)
        pilot.runtime = replace(pilot.runtime, _working={})
    _call(pilot, 0)
    assert not pilot.risk.read_state().pending
    assert pilot.risk.read_state().filled_turnover_usd == 300
    first = json.loads(pilot.objects[_marker(pilot, 1)])["metadata"]
    assert first["side"] == "buy" and first["total"] == (29 if smoke else 30)
    attempts = pilot.risk.session.read_state()["attempts"]
    ordinary = [attempts[order.orderRef] for _, order in pilot.ib.writes[-3:]]
    assert len({a["intent_id"] for a in ordinary}) == 1
    assert len({a["order_sha256"] for a in ordinary}) == 3


def test_price_drop_cannot_increase_frozen_total(monkeypatch):
    pilot = _pilot(monkeypatch)
    _call(pilot, 1)
    _fill_buy(pilot)
    _price(pilot, 8)
    for quantity in (12, 8):
        _call(pilot, 1)
        assert pilot.ib.writes[-1][1].totalQuantity == quantity
        _fill_buy(pilot)
    _call(pilot, 0)
    assert sum(order.totalQuantity for _, order in pilot.ib.writes) == 30


def test_opposite_side_after_fill_is_dropped(monkeypatch):
    pilot = _pilot(monkeypatch)
    _call(pilot, 1)
    _fill_buy(pilot)
    _price(pilot, 31)
    _call(pilot, 0)
    _call(pilot, 0)


def test_bound_check_recomputes_child_from_fresh_target(monkeypatch):
    pilot = _pilot(monkeypatch)
    for _ in range(2):
        _call(pilot, 1)
        _fill_buy(pilot)
    pilot.ib.on_qualify = lambda: _price(pilot, 10.01)
    receipt = pilot.run()
    assert receipt.reasons == ("PILOT_TARGET_MISMATCH",)
    assert len(pilot.ib.writes) == 2 and not pilot.risk.read_state().pending
    pilot.ib.on_qualify = lambda: None
    _call(pilot, 1)
    assert _marker(pilot, 4) and pilot.ib.writes[-1][1].totalQuantity == 9


@pytest.mark.parametrize("status", ["Cancelled", "Rejected", "partial"])
def test_second_child_without_complete_fill_ends_only_its_symbol(monkeypatch, status):
    pilot = _pilot(monkeypatch, other=True)
    _call(pilot, 1)
    _fill_buy(pilot)
    if status == "partial":
        _call(pilot, 1)
        _fill_buy(pilot, 3)
        contract, order = pilot.ib.writes[-1]
        callback = OrderStatus(orderId=order.orderId, clientId=1, permId=order.permId, status="Cancelled",
                               filled=3, remaining=7, avgFillPrice=10)
        order.filledQuantity = 3
        pilot.ib.reqCompletedOrders = lambda apiOnly: [Trade(contract, order, OrderStatus(status="Cancelled"))]
        pilot.ib.trades = lambda: [Trade(contract, order, callback)]
        _call(pilot, 0, settled=True)
    else:
        _terminal(pilot, status)
    pilot.runtime = replace(pilot.runtime, _working={})
    _price(pilot, 9)
    _call(pilot, 1)
    assert [contract.symbol for contract, _ in pilot.ib.writes] == ["QLD", "QLD", "QNDX"]


def test_twentieth_child_alert_does_not_block_another_symbol(monkeypatch):
    pilot = _pilot(monkeypatch, cap=10, other=True)
    for _ in range(20):
        _call(pilot, 1)
        assert pilot.ib.writes[-1][0].symbol == "QLD"
        _fill_buy(pilot)
    evidence = _call(pilot, 1)
    assert evidence.alerts == ("PILOT_CHILD_LIMIT",)
    assert pilot.ib.writes[-1][0].symbol == "QNDX"
    assert not any(key.endswith("/qld/21.json") for key in pilot.objects)


@pytest.mark.parametrize("fault", ["orphan", "legacy", "price"])
def test_unproven_marker_cannot_reuse_an_earlier_fill(monkeypatch, fault):
    pilot = _pilot(monkeypatch, other=True)
    _call(pilot, 1)
    _fill_buy(pilot)
    key = _marker(pilot, 1)
    marker = json.loads(pilot.objects[key])
    if fault == "orphan":
        # Child two was claimed at the same size and price but never received a grant.
        marker["marker_key"] = marker["marker_key"].removesuffix("/1") + "/2"
        key = key.removesuffix("/1.json") + "/2.json"
    elif fault == "legacy":
        marker["metadata"] = {}
    else:
        marker["metadata"]["limit_price"] = 9.99
    pilot.objects[key] = json.dumps(marker)
    _call(pilot, 1)
    assert pilot.ib.writes[-1][0].symbol == "QNDX"
