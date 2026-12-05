"""Offline tests for the isolated ``POST /v2-paper-execute`` route."""

from __future__ import annotations

from datetime import datetime, timezone
import importlib
import json
import logging
import sys
from types import SimpleNamespace

from ib_insync import LimitOrder as _RealLimitOrder, MarketOrder as _RealMarketOrder
import pandas_market_calendars as _real_pmc
import pytest
from quant_platform_kit.risk import central_halt

SCHEMA = "qsl.ibkr.v2_paper_execute_response.v1"
PAPER_ACCOUNT = "DUR000001"
# Friday 10:30 ET (15:30 UTC) inside regular NYSE trading hours.
REGULAR_SESSION_NOW = datetime(2026, 12, 4, 15, 30, 0, tzinfo=timezone.utc)


def _route_mod():
    return importlib.import_module("interactive_brokers_platform.application.v2_paper_execute_route")


def _group(account: str = PAPER_ACCOUNT, mode: str = "paper") -> str:
    return json.dumps({
        "groups": {"default": {
            "ib_gateway_instance_name": "127.0.0.1", "ib_gateway_mode": mode,
            "ib_client_id": 1, "account_ids": [account],
        }}
    })


def _target(execution_mode: str = "paper", dry_run_only: bool = True) -> str:
    return json.dumps({
        "platform_id": "ibkr", "strategy_profile": "global_etf_rotation",
        "dry_run_only": dry_run_only, "execution_mode": execution_mode,
    })


def _env(**overrides):
    values = {
        "IBKR_V2_PAPER_EXECUTE_ENABLED": "true",
        "IBKR_DRY_RUN_ONLY": "false",
        "RUNTIME_TARGET_ENABLED": "false",
        "IBKR_CASH_ONLY_EXECUTION": "true",
        "IBKR_V2_PAPER_FROZEN_NAV_USD": "50000",
        "IB_ACCOUNT_GROUP_CONFIG_JSON": _group(),
        "RUNTIME_TARGET_JSON": _target(),
        "IB_GATEWAY_INSTANCE_NAME": "127.0.0.1",
        "IB_GATEWAY_PORT": "4002",
    }
    values.update(overrides)
    return values


def _valid_body(**overrides):
    prices = {"QLD": 105.0, "QQQ": 520.0, "GLD": 245.0, "XLK": 235.0, "SCHD": 28.0, "SHY": 82.0, "SPY": 500.0, "IEF": 80.0}
    body = {
        "frozen_paper_nav_usd": 50000.0, "prior_net_deposits_usd": 50000.0,
        "ending_equity_usd": 50000.0, "settled_cash_usd": 50000.0,
        "prior_regime_risk_on": True,
        "prior_hwm_state": {"equity_usd": 50000.0, "governed_hwm_usd": 50000.0, "external_reserve_h_usd": 0.0},
        "monthly_total_returns": {
            "QQQ": [0.03] * 12, "SPY": [0.01] * 12, "XLK": [0.04] * 12,
            "IEF": [0.005] * 12, "GLD": [0.0] * 12, "SHY": [0.001] * 12,
        },
        "spy_daily_closes": [500.0 + i * 0.25 for i in range(210)],
        "prices_usd": prices,
        "current_shares": {},
        "quotes": {sym: {"bid": round(px * 0.9999, 4), "ask": round(px * 1.0001, 4)} for sym, px in prices.items()},
    }
    body.update(overrides)
    return body


def _clear_halt_marker() -> dict[str, object]:
    return central_halt.build_halt_marker(
        halted=False, reason="paper_active", actor="owner-test", updated_at=REGULAR_SESSION_NOW
    )


class _FakeIB:
    def __init__(self, *, open_trades=(), fail_heartbeat: bool = False):
        self.placed: list[tuple[object, object]] = []
        self.disconnected = False
        self._open_trades = list(open_trades)
        self._fail_heartbeat = fail_heartbeat
        self._next_id = 100

    def reqCurrentTime(self):
        if self._fail_heartbeat:
            raise TimeoutError("gateway heartbeat timeout")
        return REGULAR_SESSION_NOW

    def positions(self):
        return []

    def openTrades(self):
        return list(self._open_trades)

    def qualifyContracts(self, *contracts):
        return list(contracts)

    def placeOrder(self, contract, order):
        self._next_id += 1
        order.orderId = self._next_id
        self.placed.append((contract, order))
        return SimpleNamespace(
            order=order,
            orderStatus=SimpleNamespace(status="Submitted", filled=0.0, avgFillPrice=0.0),
        )

    def disconnect(self):
        self.disconnected = True


@pytest.mark.parametrize(
    ("env_overrides", "expected_reason"),
    [
        ({"IBKR_V2_PAPER_EXECUTE_ENABLED": None}, "v2_paper_execute_disabled"),
        ({"IBKR_V2_PAPER_EXECUTE_ENABLED": "false"}, "v2_paper_execute_disabled"),
        ({"IBKR_V2_PAPER_EXECUTE_ENABLED": " true "}, "invalid_v2_paper_execute_flag"),
        ({"RUNTIME_TARGET_ENABLED": "true"}, "runtime_target_must_be_disabled"),
        ({"IBKR_CASH_ONLY_EXECUTION": " true "}, "cash_only_execution_required"),
        ({"IB_ACCOUNT_GROUP_CONFIG_JSON": _group(mode="live")}, "paper_gateway_required"),
        ({"IB_GATEWAY_PORT": "4001"}, "paper_gateway_port_required"),
        ({"RUNTIME_TARGET_JSON": _target(execution_mode="live", dry_run_only=False)}, "paper_runtime_target_required"),
        ({"IB_ACCOUNT_GROUP_CONFIG_JSON": _group(account="U00000003")}, "paper_account_binding_required"),
        ({"IBKR_V2_PAPER_FROZEN_NAV_USD": "   "}, "invalid_frozen_nav_env"),
        ({"IBKR_V2_PAPER_FROZEN_NAV_USD": "40000"}, "frozen_nav_mismatch"),
        ({"IBKR_DRY_RUN_ONLY": "true"}, "dry_run_only_enabled"),
        ({"IBKR_DRY_RUN_ONLY": " false "}, "invalid_dry_run_flag"),
    ],
)
def test_execution_guards_refuse_fail_closed(strategy_module_factory, env_overrides, expected_reason):
    module = strategy_module_factory(**_env(**env_overrides))
    res = module.app.test_client().post("/v2-paper-execute", json=_valid_body())
    assert res.status_code == 403
    assert res.get_json() == {"status": "refused", "reason": expected_reason}


def test_account_binding_and_required_prior_hwm(strategy_module_factory):
    module = strategy_module_factory(**_env())
    client = module.app.test_client()
    assert client.post("/v2-paper-execute", json=_valid_body(account_id="U00000003")).status_code == 403
    assert client.post("/v2-paper-execute", json=_valid_body(account_id="DUR999999")).get_json() == {
        "status": "refused", "reason": "account_id_mismatch"
    }
    no_hwm = _valid_body()
    del no_hwm["prior_hwm_state"]
    res = client.post("/v2-paper-execute", json=no_hwm)
    assert res.status_code == 400
    assert res.get_json() == {"status": "rejected", "reason": "prior_hwm_state_required"}


def test_dry_run_override_skips_gateway_and_places_zero_orders(monkeypatch, strategy_module_factory):
    module = strategy_module_factory(**_env(IBKR_DRY_RUN_ONLY="true"))
    exec_route = _route_mod()
    monkeypatch.setattr(exec_route, "_connect_ib", lambda *a, **k: pytest.fail("must not connect"))
    res = module.app.test_client().post("/v2-paper-execute", json=_valid_body(dry_run=True))
    assert res.status_code == 200
    data = res.get_json()
    assert data["ok"] is True and data["dry_run_only"] is True and data["orders_placed"] == 0
    assert data["live_enabled"] is False


def test_real_end_to_end_paper_execution_through_all_guards(monkeypatch, strategy_module_factory):
    """Exercise real plan_v2_paper_cycle + V2PreSubmitGuardedExecutionPort + QPK submit_order_intent."""
    from quant_platform_kit.common import session_guarded_execution_port as session_guard

    module = strategy_module_factory(**_env())
    monkeypatch.setattr(session_guard, "datetime", datetime)
    monkeypatch.setitem(sys.modules, "pandas_market_calendars", _real_pmc)
    monkeypatch.setattr(sys.modules["ib_insync"], "LimitOrder", _RealLimitOrder)
    monkeypatch.setattr(sys.modules["ib_insync"], "MarketOrder", _RealMarketOrder)
    exec_route = _route_mod()
    fake_ib = _FakeIB()
    monkeypatch.setattr(exec_route, "_connect_ib", lambda *a, **k: fake_ib)
    monkeypatch.setattr(exec_route, "load_halt_marker", _clear_halt_marker)
    monkeypatch.setattr(exec_route, "_utc_now", lambda: REGULAR_SESSION_NOW)
    orig_handle = exec_route.handle_v2_paper_execute
    monkeypatch.setattr(
        exec_route, "handle_v2_paper_execute",
        lambda m: orig_handle(m, order_wait_seconds=0.0),
    )

    res = module.app.test_client().post("/v2-paper-execute", json=_valid_body())
    data = res.get_json()
    assert res.status_code == 200, (data.get("session_rejected_reasons"), data.get("rejected_reports"), data.get("blocked_decisions"))
    assert data["schema"] == SCHEMA and data["ok"] is True
    assert data["paper_enabled"] is True and data["live_enabled"] is False
    assert data["orders_placed"] == len(fake_ib.placed) == 6
    assert all(order.account == PAPER_ACCOUNT and order.tif == "DAY" for _, order in fake_ib.placed)
    assert fake_ib.disconnected is True


def test_blocks_on_drawdown_open_orders_failed_heartbeat_and_missing_halt(monkeypatch, strategy_module_factory):
    module = strategy_module_factory(**_env())
    exec_route = _route_mod()
    monkeypatch.setattr(exec_route, "_utc_now", lambda: REGULAR_SESSION_NOW)
    client = module.app.test_client()

    # 1. Drawdown 50k -> 35k triggers OD-12 NO_NEW_RISK (0 orders placed).
    ib_dd = _FakeIB()
    monkeypatch.setattr(exec_route, "_connect_ib", lambda *a, **k: ib_dd)
    monkeypatch.setattr(exec_route, "load_halt_marker", _clear_halt_marker)
    dd_res = client.post("/v2-paper-execute", json=_valid_body(ending_equity_usd=35000.0, settled_cash_usd=35000.0))
    assert dd_res.status_code == 200 and dd_res.get_json()["orders_placed"] == 0 and ib_dd.placed == []

    # 2. Existing open working BUY order refuses duplicate cycle (422, 0 orders).
    working_buy = SimpleNamespace(
        contract=SimpleNamespace(secType="STK", symbol="QQQ"),
        order=SimpleNamespace(account=PAPER_ACCOUNT, action="BUY", totalQuantity=5),
        orderStatus=SimpleNamespace(status="Submitted", remaining=5),
    )
    ib_open = _FakeIB(open_trades=[working_buy])
    monkeypatch.setattr(exec_route, "_connect_ib", lambda *a, **k: ib_open)
    open_res = client.post("/v2-paper-execute", json=_valid_body())
    assert open_res.status_code == 422
    assert open_res.get_json()["session_rejected_reasons"] == ["pending_open_orders_present"]
    assert ib_open.placed == []

    # 3. Failed reqCurrentTime emits failed heartbeat and blocks before submit (422, 0 orders).
    ib_hb = _FakeIB(fail_heartbeat=True)
    monkeypatch.setattr(exec_route, "_connect_ib", lambda *a, **k: ib_hb)
    hb_res = client.post("/v2-paper-execute", json=_valid_body())
    assert hb_res.status_code == 422 and hb_res.get_json()["orders_placed"] == 0
    assert hb_res.get_json()["blocked_decisions"] and ib_hb.placed == []

    # 4. Missing halt marker fails closed (422, 0 orders).
    ib_halt = _FakeIB()
    monkeypatch.setattr(exec_route, "_connect_ib", lambda *a, **k: ib_halt)
    monkeypatch.setattr(exec_route, "load_halt_marker", lambda: None)
    halt_res = client.post("/v2-paper-execute", json=_valid_body())
    assert halt_res.status_code == 422 and halt_res.get_json()["orders_placed"] == 0
    assert halt_res.get_json()["blocked_decisions"] and ib_halt.placed == []


def test_sanitizes_unexpected_error_in_response_and_logs(monkeypatch, caplog, strategy_module_factory):
    module = strategy_module_factory(**_env())
    exec_route = _route_mod()
    monkeypatch.setattr(
        exec_route, "_connect_ib", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("secret account U123"))
    )
    with caplog.at_level(logging.ERROR, logger=exec_route.__name__):
        res = module.app.test_client().post("/v2-paper-execute", json=_valid_body())
    assert res.status_code == 503
    assert res.get_json() == {"status": "error", "reason": "v2_paper_execute_failed"}
    assert "secret account U123" not in caplog.text
