"""Frozen V2 signal weights through pilot sizing and the synthetic live factory."""

from dataclasses import replace
from decimal import Decimal as D
from unittest.mock import Mock

import pytest
from quant_platform_kit.risk.capital_scaling import RiskAction
from quant_platform_kit.risk.pilot_execution_limits import (
    PilotLimitError, PilotQuote, PilotReservation, substitution_digest,
)

from interactive_brokers_platform.application.v2_pilot_children import PilotChild
from interactive_brokers_platform.application.v2_pilot_plan import (
    PilotScalingState,
    QQQM_SUBSTITUTION_DIGEST,
    SUBSTITUTION_DIGEST,
    V2Weights,
    build_pilot_planner,
    build_scaling_reader,
)
from tests.pilot_live_support import Harness
from tests.test_v2_pilot_config import BINDING, NOW, TABLE, config
from tests.test_v2_pilot_facts import DAY, FakeIB, collect
from tests.test_v2_pre_submit_guard import (
    _normal_decision, _no_new_risk_decision, _pause_decision, _yellow_decision,
)

SYMBOLS = frozenset(TABLE.values())
LIMITS = replace(config().limits, allowed_symbols=SYMBOLS)
SCALING = _normal_decision()


def _snapshot(*, holdings=None, working=(), settled="990", available="987", quotes=None):
    snapshot = collect(FakeIB())
    if quotes is None:
        quotes = {
            symbol: PilotQuote(symbol, D("19.99"), D(20), "USD", "feed", NOW)
            for symbol in SYMBOLS
        }
    exposure = replace(
        snapshot.risk.exposure, holdings=holdings or {}, quotes=quotes, working=working,
    )
    return replace(
        snapshot, risk=replace(snapshot.risk, exposure=exposure),
        settled_cash_usd=D(settled), available_settled_cash_usd=D(available),
    )


def _plan(weights, *, frozen=None, limits=LIMITS, snapshot=None, scaling=SCALING):
    inputs = V2Weights(weights if frozen is None else frozen, weights, True, ())
    planner = build_pilot_planner(lambda *_: inputs)
    return planner(DAY, snapshot or _snapshot(), limits, scaling)


def test_multisymbol_substitution_exact_floor_sells_first_and_no_double_scaling():
    frozen = {symbol: 0.125 for symbol in TABLE}
    weights = {symbol: 0.10 for symbol in TABLE}
    weights["QQQ"] = 0.1199
    port = Mock(return_value=V2Weights(frozen, weights, True, ()))
    snapshot = _snapshot(holdings={"QNDX": D(13), "XLK": D(7), "GLDM": D(2)})
    planner = build_pilot_planner(port)
    plan = planner(DAY, snapshot, LIMITS, SCALING)
    port.assert_called_once_with(DAY, SCALING, snapshot)
    assert plan.is_valid and not plan.reason_codes
    assert plan.frozen_targets == dict.fromkeys(SYMBOLS, D("0.125"))
    assert plan.targets == {TABLE[k]: D(str(v)) for k, v in weights.items()}
    assert len(plan.orders) == 8 and {o.symbol for o in plan.orders} == SYMBOLS
    assert [o.side for o in plan.orders] == ["sell"] * 2 + ["buy"] * 6
    exposure = snapshot.risk.exposure
    for order in plan.orders:
        symbol = order.symbol
        quote = exposure.quotes[symbol]
        assert quote.ask is not None
        target = exposure.nav_usd * plan.targets[symbol] // quote.ask
        held = exposure.holdings.get(symbol, D(0))
        assert type(order.quantity) is int
        delta = target - held if order.side == "buy" else held - target
        assert order.quantity == min(delta, LIMITS.max_order_notional_usd // quote.ask)
        assert (order.order_type, order.time_in_force, order.account_id) == ("limit", "DAY", None)
        assert D(str(order.limit_price)) == (quote.ask if order.side == "buy" else quote.bid)
    weights.clear()
    assert plan.targets["QNDX"] == D("0.1199")


def test_real_factory_checks_exact_quantity_on_initial_and_final_pass(monkeypatch):
    harness = Harness(monkeypatch, smoke_complete=True)
    harness.initialize()
    weights = V2Weights({"QLD": 0.12}, {"QLD": 0.1}, True, ())
    harness.runtime = replace(
        harness.runtime,
        plan=build_pilot_planner(lambda *_: weights),
        build_scaling_reader=lambda: build_scaling_reader(lambda: _row(SCALING)),
    )
    receipt = harness.run()
    assert receipt.status == "completed", receipt.reasons
    [(contract, order)] = harness.ib.writes
    assert (contract.symbol, order.totalQuantity, order.lmtPrice) == ("QLD", 2, 50)


def test_entire_table_digest_is_stable_and_approval_is_required():
    assert substitution_digest(TABLE) == SUBSTITUTION_DIGEST
    assert SUBSTITUTION_DIGEST == "4e443b19f7393ffa5cd2f805a3f5bd9e1aae9d163697685a51337c3cf4a978a3"
    assert substitution_digest(TABLE | {"QQQ": "QQQM"}) == QQQM_SUBSTITUTION_DIGEST
    assert QQQM_SUBSTITUTION_DIGEST != SUBSTITUTION_DIGEST
    for unapproved in ("", "a" * 64, substitution_digest(TABLE | {"GLD": "GLD"})):
        with pytest.raises(PilotLimitError, match="APPROVAL"):
            build_pilot_planner(Mock())(DAY, _snapshot(), replace(LIMITS, substitution_digest=unapproved), SCALING)


@pytest.mark.parametrize("change", [
    {"substitution_digest": QQQM_SUBSTITUTION_DIGEST},
    {"substitution_table": TABLE | {"QQQ": "QQQM"}},
    {"substitution_table": {"QLD": "QLD"}},
])
def test_table_and_digest_must_both_match_before_signals(change):
    signals = Mock()
    with pytest.raises(PilotLimitError, match="APPROVAL"):
        build_pilot_planner(signals)(DAY, _snapshot(), replace(LIMITS, **change), SCALING)
    signals.assert_not_called()


def test_qqqm_only_by_approval_and_never_by_price_or_symbol_availability():
    quote = PilotQuote("QQQM", D("24.99"), D(25), "USD", "feed", NOW)
    limits = replace(LIMITS, allowed_symbols=frozenset({"QQQM"}))
    snapshot = _snapshot(quotes={"QQQM": quote})
    inputs = V2Weights({"QQQ": 0.1}, {"QQQ": 0.1}, True, ())
    planner = build_pilot_planner(lambda *_: inputs)
    approved = replace(limits, substitution_table=TABLE | {"QQQ": "QQQM"},
                       substitution_digest=QQQM_SUBSTITUTION_DIGEST)
    plan = planner(DAY, snapshot, approved, SCALING)
    assert plan.targets == {"QQQM": D("0.1")}
    assert [(o.symbol, o.quantity) for o in plan.orders] == [("QQQM", 4)]
    blocked = _plan({"QQQ": 0.1}, snapshot=snapshot, limits=limits)
    assert not blocked.orders and blocked.reason_codes == ("PILOT_SYMBOL_NOT_ALLOWED",)
    with pytest.raises(PilotLimitError, match="QUOTE"):
        _plan({"QQQ": 0.1}, snapshot=snapshot)


@pytest.mark.parametrize("symbol", ["QNDX", "QQQM", "GLDM", "SPYM", "OTHER"])
def test_execution_aliases_and_unknown_signals_rejected(symbol):
    with pytest.raises(PilotLimitError, match="SYMBOL"):
        _plan({"QQQ": 0.1, symbol: 0.1})


def test_no_liquidation_of_holdings_outside_static_table():
    limits = replace(LIMITS, allowed_symbols=SYMBOLS | {"QQQM"})
    with pytest.raises(PilotLimitError, match="SYMBOL"):
        _plan({"QQQ": 0.1}, limits=limits, snapshot=_snapshot(holdings={"QQQM": D(1)}))


@pytest.mark.parametrize("weights", [{}, {"QQQ": 0}, dict.fromkeys(TABLE, 0)])
def test_zero_is_no_trade_even_with_holdings(weights):
    plan = _plan(weights, snapshot=_snapshot(holdings={"QNDX": D(5)}))
    assert not plan.is_valid and plan.orders == ()
    assert plan.reason_codes == ("PILOT_ALL_ZERO_TARGETS",)


def test_invalid_signal_preserves_original_reasons_and_never_proposes_orders():
    inputs = V2Weights({"SHY": 1}, {"SHY": 1}, False, ("SIGNAL_INVALID",))
    plan = build_pilot_planner(Mock(return_value=inputs))
    result = plan(DAY, _snapshot(), LIMITS, SCALING)
    assert not result.is_valid and not result.orders and result.reason_codes == inputs.reason_codes


@pytest.mark.parametrize("weights, frozen", [
    ({"QQQ": 0.2}, {"QQQ": 0.1}), ({"QQQ": 0.1}, {"SPY": 0.1}),
    ({"QQQ": -0.1}, {"QQQ": 0.1}), ({"SHY": 1.01}, {"SHY": 1.01}),
])
def test_qpk_rejects_malformed_or_increased_targets(weights, frozen):
    result = _plan(weights, frozen=frozen)
    assert not result.is_valid and result.reason_codes and not result.orders


ROUNDED = {"GLD": 0.11812499999999998, "IEF": 0.05512499999999999, "SCHD": 0.135, "SHY": 0.6917500000000001}


def test_float_rounding_of_a_full_portfolio_cannot_refuse_it():
    assert sum(D(repr(w)) for w in ROUNDED.values()) == D("1.00000000000000007")
    result = _plan(ROUNDED)
    assert result.is_valid and result.orders and sum(result.targets.values()) == 1
    assert result.targets == {TABLE[s]: D(repr(w)) for s, w in ROUNDED.items()} | {TABLE["SHY"]: D("0.69175000000000003")}


@pytest.mark.parametrize("excess", [1e-11, 0.0001])
def test_real_excess_over_the_full_portfolio_is_still_refused(excess):
    result = _plan(ROUNDED | {"SHY": ROUNDED["SHY"] + excess})
    assert not result.is_valid and result.reason_codes == ("PILOT_POSITION_LIMIT",) and not result.orders


@pytest.mark.parametrize("settled, available, count", [
    ("103", "100", 1), ("103", "99.99", 0), ("102.99", "100", 0),
    ("203", "200", 1), ("204", "201", 2), ("99", "96", 0),
])
def test_cash_reserve_fees_and_tighter_snapshot_never_clip_a_buy(settled, available, count):
    plan = _plan({"QQQ": 0.1, "GLD": 0.1}, snapshot=_snapshot(settled=settled, available=available))
    assert plan.is_valid and len(plan.orders) == count
    assert all(o.quantity == 5 for o in plan.orders)


def test_no_sale_proceeds_and_reserve_comes_from_limits():
    snapshot = _snapshot(holdings={"QNDX": D(20)}, settled="105", available="102")
    limits = replace(LIMITS, cash_reserve_usd=D(4))
    plan = _plan({"GLD": 0.1}, snapshot=snapshot, limits=limits)
    assert [(o.side, o.symbol, o.quantity) for o in plan.orders] == [("sell", "QNDX", 5)]
    assert len(_plan({"GLD": 0.1}, snapshot=snapshot).orders) == 2


@pytest.mark.parametrize("held", [4, 6])
def test_no_trade_band_on_whole_share_delta_for_both_sides(held):
    snapshot = _snapshot(holdings={"GLDM": D(held)})
    for band, count in (("200.01", 0), ("200", 0), ("199.99", 1)):
        limits = replace(LIMITS, no_trade_band_bps=D(band))
        result = _plan({"GLD": 0.1}, limits=limits, snapshot=snapshot)
        assert result.is_valid and len(result.orders) == count


@pytest.mark.parametrize("field", ["cash_reserve_usd", "no_trade_band_bps"])
def test_no_defaults_for_missing_or_negative_limits(field):
    for value in (None, D(-1), D("NaN"), False):
        with pytest.raises(PilotLimitError, match="APPROVAL"):
            _plan({"GLD": 0.1}, limits=replace(LIMITS, **{field: value}))


def test_infinite_ask_cannot_turn_a_positive_target_into_a_liquidation():
    quote = PilotQuote("SHY", D("49.99"), D("Infinity"), "USD", "feed", NOW)
    snapshot = _snapshot(holdings={"SHY": D(2)}, quotes={"SHY": quote})
    with pytest.raises(PilotLimitError, match="QUOTE"):
        _plan({"SHY": 0.1}, snapshot=snapshot)


def _working(side, quantity):
    return PilotReservation(
        "key", BINDING.account_key, DAY, "QNDX", side, D(quantity), D(20), D(quantity * 20)
    )


@pytest.mark.parametrize("held, side, count", [(0, "buy", 1), (10, "sell", 1), (3, "buy", 0)])
def test_same_side_working_quantity_is_subtracted_exactly_once(held, side, count):
    snapshot = _snapshot(holdings={"QNDX": D(held)}, working=(_working(side, 2),))
    result = _plan({"QQQ": 0.1}, snapshot=snapshot)
    assert len(result.orders) == count and all(o.quantity == 3 for o in result.orders)


def test_working_buy_and_fee_are_reserved_once():
    working = (_working("buy", 2),)
    for settled, count in (("104", 1), ("103.99", 0)):
        snapshot = _snapshot(working=working, settled=settled, available="60")
        assert len(_plan({"QQQ": 0.1}, snapshot=snapshot).orders) == count


@pytest.mark.parametrize("side, qty", [("sell", 1), ("buy", 6)])
def test_conflicting_or_excess_working_orders_block(side, qty):
    with pytest.raises(PilotLimitError, match="TARGET_MISMATCH"):
        _plan({"QQQ": 0.1}, snapshot=_snapshot(working=(_working(side, qty),)))


@pytest.mark.parametrize("held", [0, 10])
def test_approved_limit_deviation_applies_to_bid_and_ask(held):
    with pytest.raises(PilotLimitError, match="LIMIT_DEVIATION"):
        _plan({"SPY": 0.1}, limits=replace(LIMITS, max_limit_deviation_bps=D(2)),
              snapshot=_snapshot(holdings={"SPYM": D(held)}))


def _row(decision):
    return PilotScalingState(
        decision.state, decision.action, decision.nav_s, decision.dd_eff_current,
        decision.drawdown, decision.within_budget,
    )


@pytest.mark.parametrize("decision", [
    SCALING, _yellow_decision(), _pause_decision(), _no_new_risk_decision(),
])
def test_one_read_only_decision_for_each_cycle_even_when_day_roll_changes(decision):
    first = _row(decision)
    next_day = _row(_pause_decision())
    read_state = Mock(side_effect=[first, next_day])
    cycle = build_scaling_reader(read_state)
    assert cycle() == decision and cycle() is cycle()
    read_state.assert_called_once_with()
    another = build_scaling_reader(read_state)
    assert another() == _pause_decision() and another() is not cycle()
    assert cycle() == decision and first == _row(decision) and read_state.call_count == 2


@pytest.mark.parametrize("change", [
    {"action": "NORMAL"}, {"state": None}, {"within_budget": 1},
    {"drawdown": float("nan")}, {"dd_eff_current": 0}, {"nav_s": -1},
])
def test_bad_scaling_state_fails_closed(change):
    with pytest.raises(ValueError):
        build_scaling_reader(lambda: replace(_row(SCALING), **change))


def test_hold_or_no_lambda_never_produces_orders():
    for scaling in (_no_new_risk_decision(), replace(_no_new_risk_decision(), action=RiskAction.NORMAL)):
        plan = _plan({"QQQ": 0.1}, scaling=scaling)
        assert plan.reason_codes == ("OD12_NO_NEW_RISK",) and not plan.orders


def test_factory_uses_one_scaling_reader_for_plan_guard_and_final(monkeypatch):
    from interactive_brokers_platform.application import v2_pilot_live_factory as factory

    harness = Harness(monkeypatch)
    harness.initialize()
    state = Mock(return_value=_row(SCALING))
    readers = []
    seen = []

    def build():
        read = build_scaling_reader(state)
        readers.append(read)
        return read

    def plan(day, snapshot, limits, scaling, claimed):
        seen.append(scaling)
        return harness.plan

    original = factory._PilotCycle._final

    def final(cycle, order):
        assert cycle.read_scaling is cycle.port._load_capital_scaling_decision is readers[1]
        assert cycle.scaling is seen[1] is readers[1]()
        original(cycle, order)

    monkeypatch.setattr(factory._PilotCycle, "_final", final)
    harness.runtime = replace(harness.runtime, build_scaling_reader=build, plan=plan)
    order_plan = harness.plan
    harness.plan = replace(order_plan, orders=())
    assert harness.run().status == "completed" and not harness.ib.writes
    state.assert_called_once_with()
    assert len(readers) == 1 and seen[0] is readers[0]()
    harness.plan = order_plan
    assert harness.run().status == "completed" and len(harness.ib.writes) == 1
    assert len(readers) == state.call_count == 2 and readers[1] is not readers[0]
    assert harness.run().reasons == ("PILOT_RECONCILIATION_REQUIRED",)
    assert len(readers) == state.call_count == 2


@pytest.mark.parametrize("settled, count", [("144", 1), ("143.99", 0)])
def test_claimed_working_buy_still_costs_cash_and_a_fee(settled, count):
    weights = {"QQQ": 0.1, "SHY": 0.1}
    snapshot = _snapshot(working=(_working("buy", 2),), settled=settled)
    planner = build_pilot_planner(lambda *_: V2Weights(weights, weights, True, ()))
    plan = planner(DAY, snapshot, LIMITS, SCALING, lambda symbol, *_: None if symbol == "QNDX" else PilotChild())
    assert plan.targets == plan.frozen_targets == {"QNDX": D("0.1"), "SHY": D("0.1")}
    assert [order.symbol for order in plan.orders] == ["SHY"] * count


def test_claim_cannot_hide_an_invalid_target_or_working_order():
    weights = {"QQQ": 0.1}
    claimed = Mock(return_value=True)
    invalid = build_pilot_planner(lambda *_: V2Weights({"QQQ": 0.05}, weights, True, ()))
    assert invalid(DAY, _snapshot(), LIMITS, SCALING, claimed).reason_codes == ("PILOT_TARGET_LIMIT",)
    claimed.assert_not_called()
    planner = build_pilot_planner(lambda *_: V2Weights(weights, weights, True, ()))
    with pytest.raises(PilotLimitError, match="TARGET_MISMATCH"):
        planner(DAY, _snapshot(working=(_working("sell", 1),)), LIMITS, SCALING, claimed)


def test_child_uses_sell_ask_and_buy_budget_after_sizing():
    snapshot = _snapshot(holdings={"QNDX": D(20)}, available="81")
    limits = replace(LIMITS, max_order_notional_usd=D("99.99"))
    plan = _plan({"GLD": 0.2}, limits=limits, snapshot=snapshot)
    # Five shares at the sell limit would fit, but five at the ask would exceed the cap.
    assert [(o.side, o.quantity) for o in plan.orders] == [("sell", 4), ("buy", 4)]
    limits = replace(limits, max_order_notional_usd=D("19.99"))
    assert not _plan({"GLD": 0.2}, limits=limits, snapshot=snapshot).orders
