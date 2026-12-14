"""Strict pilot construction pins defensive_symbols to the frozen cash proxy."""

from types import SimpleNamespace
from typing import Any, cast

import pytest

from interactive_brokers_platform.application.v2_pre_submit_guard import V2PreSubmitBlocked
from interactive_brokers_platform.application.v2_pre_submit_pilot_wiring import StrictPilotWiring
from quant_platform_kit.risk.v2_policy import load_v2_policy
from tests.test_v2_pre_submit_guard import (
    NOW, _Clock, _Delegate, _order, _healthy_observations, _clear_marker,
    _paper_config, _pause_decision, PaperPositionSnapshot,
    V2PreSubmitGuardedExecutionPort,
)


class _StrictInner:
    def __init__(self, delegate, **_kwargs):
        self.delegate = delegate

    def submit_order(self, order):
        return self.delegate.submit_order(order)


@pytest.fixture(autouse=True)
def _strict_port_stub(monkeypatch):
    monkeypatch.setattr(
        "quant_platform_kit.common.pilot_cap_guarded_execution_port.StrictPilotCapGuardedExecutionPort",
        _StrictInner,
    )


def _guard(delegate, **overrides):
    return V2PreSubmitGuardedExecutionPort(
        delegate, config=_paper_config(**overrides),
        load_halt_marker=lambda: _clear_marker(NOW),
        load_heartbeat_observations=lambda: _healthy_observations(NOW),
        load_capital_scaling_decision=lambda: _pause_decision(),
        load_paper_positions=lambda: PaperPositionSnapshot(NOW, {"QQQ": 100.0, "SHY": 100.0}),
        now=_Clock(NOW),
        strict_pilot=StrictPilotWiring(guard=cast(Any, SimpleNamespace()), load_facts=lambda _order: cast(Any, None)),
    )


def test_frozen_policy_cash_proxy_is_shy():
    row = load_v2_policy().spec["drawdown_action_table"]["two_thirds"]
    assert row["new_money_destination"] == "SHY"


@pytest.mark.parametrize("symbols", [
    frozenset({"QQQ"}),
    frozenset({"SHY", "QQQ"}),
    frozenset(),
])
def test_non_cash_proxy_defensive_symbols_rejected_at_construction(symbols):
    with pytest.raises(ValueError, match="DEFENSIVE_SYMBOLS_NOT_FROZEN_CASH_PROXY"):
        _guard(_Delegate(), defensive_symbols=symbols)


def test_exact_cash_proxy_is_accepted():
    assert _guard(_Delegate(), defensive_symbols=frozenset({"SHY"})) is not None


def test_pause_new_money_exception_admits_only_cash_proxy():
    delegate = _Delegate()
    guard = _guard(delegate)
    guard.submit_order(_order(symbol="SHY"))
    assert len(delegate.submitted) == 1
    with pytest.raises(V2PreSubmitBlocked) as blocked:
        guard.submit_order(_order(symbol="QQQ"))
    assert blocked.value.reason_codes == ("OD12_PAUSE_NEW_MONEY",)
    assert len(delegate.submitted) == 1
