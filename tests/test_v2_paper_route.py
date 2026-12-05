"""Offline tests for the isolated ``POST /v2-paper-dry-run`` route."""

from __future__ import annotations

import json
import math

import pytest

import interactive_brokers_platform.application.v2_paper_route as v2_paper_route

PAPER_ACCOUNT = "DU0000001"
PAPER_GROUP_CONFIG_JSON = json.dumps(
    {
        "groups": {
            "default": {
                "ib_gateway_instance_name": "127.0.0.1",
                "ib_gateway_mode": "paper",
                "ib_client_id": 1,
                "account_ids": [PAPER_ACCOUNT],
            }
        }
    }
)
LIVE_GROUP_CONFIG_JSON = json.dumps(
    {
        "groups": {
            "default": {
                "ib_gateway_instance_name": "127.0.0.1",
                "ib_gateway_mode": "live",
                "ib_client_id": 1,
                "account_ids": ["U00000003"],
            }
        }
    }
)


def _target_json(*, execution_mode: str = "paper", dry_run_only: bool = True) -> str:
    return json.dumps(
        {
            "platform_id": "ibkr",
            "strategy_profile": "global_etf_rotation",
            "dry_run_only": dry_run_only,
            "execution_mode": execution_mode,
        }
    )


def _env(**overrides):
    values = {
        "IBKR_V2_PAPER_ROUTE_ENABLED": "true",
        "IBKR_DRY_RUN_ONLY": "true",
        "RUNTIME_TARGET_ENABLED": "false",
        "IB_ACCOUNT_GROUP_CONFIG_JSON": PAPER_GROUP_CONFIG_JSON,
        "RUNTIME_TARGET_JSON": _target_json(),
        "IB_GATEWAY_INSTANCE_NAME": "127.0.0.1",
        "IB_GATEWAY_PORT": None,
        "IBKR_V2_PAPER_SERVICE_NAME": None,
    }
    values.update(overrides)
    return values


def _returns() -> dict[str, list[float]]:
    return {
        "QQQ": [0.03] * 12,
        "SPY": [0.01] * 12,
        "XLK": [0.04] * 12,
        "IEF": [0.005] * 12,
        "GLD": [0.0] * 12,
        "SHY": [0.001] * 12,
    }


def _prices() -> dict[str, float]:
    return {
        "QLD": 105.0,
        "QQQ": 520.0,
        "GLD": 245.0,
        "XLK": 235.0,
        "SCHD": 28.0,
        "SHY": 82.0,
        "SPY": 500.0,
        "IEF": 80.0,
    }


def _quotes(half_spread_bps: float = 1.0) -> dict[str, dict[str, float]]:
    full_spread = 2.0 * half_spread_bps / 10_000.0
    return {
        symbol: {"bid": price, "ask": price * (1.0 + full_spread)}
        for symbol, price in _prices().items()
    }


def _body(**overrides):
    body = {
        "frozen_paper_nav_usd": 50_000.0,
        "prior_net_deposits_usd": 50_000.0,
        "ending_equity_usd": 50_000.0,
        "settled_cash_usd": 50_000.0,
        "monthly_total_returns": _returns(),
        "spy_daily_closes": [100.0] * 199 + [110.0],
        "prior_regime_risk_on": True,
        "prices_usd": _prices(),
        "quotes": _quotes(),
    }
    body.update(overrides)
    return body


def _forbid_connect(monkeypatch, module):
    calls = []

    def _forbidden(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("the V2 paper dry-run route must not connect to IBKR")

    monkeypatch.setattr(module, "connect_ib", _forbidden)
    return calls


@pytest.mark.parametrize(
    ("flag", "expected_reason"),
    [
        (None, "v2_paper_route_disabled"),
        ("false", "v2_paper_route_disabled"),
        ("FALSE", "v2_paper_route_disabled"),
        ("0", "invalid_v2_paper_route_flag"),
        ("yes", "invalid_v2_paper_route_flag"),
        ("", "invalid_v2_paper_route_flag"),
    ],
)
def test_route_flag_defaults_to_refused(
    strategy_module_factory, monkeypatch, flag, expected_reason
):
    module = strategy_module_factory(
        **_env(IBKR_V2_PAPER_ROUTE_ENABLED=flag)
    )
    calls = _forbid_connect(monkeypatch, module)

    response = module.app.test_client().post("/v2-paper-dry-run", json=_body())

    assert response.status_code == 403
    assert response.get_json() == {
        "status": "refused",
        "reason": expected_reason,
    }
    assert calls == []


@pytest.mark.parametrize(
    ("overrides", "expected_reason"),
    [
        ({"IBKR_DRY_RUN_ONLY": "false"}, "dry_run_only_required"),
        (
            {"RUNTIME_TARGET_ENABLED": "true"},
            "runtime_target_enabled",
        ),
        ({"IB_GATEWAY_PORT": "4001"}, "paper_gateway_port_required"),
        (
            {
                "RUNTIME_TARGET_JSON": _target_json(
                    execution_mode="live", dry_run_only=False
                )
            },
            "paper_runtime_target_required",
        ),
        (
            {
                "IB_ACCOUNT_GROUP_CONFIG_JSON": LIVE_GROUP_CONFIG_JSON,
                "IB_GATEWAY_PORT": "4001",
            },
            "paper_gateway_required",
        ),
    ],
)
def test_boundary_guards_refuse_without_connecting(
    strategy_module_factory, monkeypatch, overrides, expected_reason
):
    module = strategy_module_factory(**_env(**overrides))
    calls = _forbid_connect(monkeypatch, module)

    response = module.app.test_client().post("/v2-paper-dry-run", json=_body())

    assert response.status_code == 403
    assert response.get_json() == {
        "status": "refused",
        "reason": expected_reason,
    }
    assert calls == []


def test_legacy_live_service_name_is_rejected(strategy_module_factory, monkeypatch):
    module = strategy_module_factory(**_env())
    calls = _forbid_connect(monkeypatch, module)

    response = module.app.test_client().post(
        "/v2-paper-dry-run",
        json=_body(service_name="soxl-soxx-trend"),
    )

    payload = response.get_json()
    assert response.status_code == 400
    assert payload["status"] == "rejected"
    assert payload["reason"] == "invalid_v2_paper_service_config"
    assert "LEGACY_LIVE_PROFILE_FORBIDDEN" in payload["config_errors"]
    assert calls == []


def test_non_paper_account_id_is_rejected(strategy_module_factory, monkeypatch):
    module = strategy_module_factory(**_env())
    calls = _forbid_connect(monkeypatch, module)

    response = module.app.test_client().post(
        "/v2-paper-dry-run",
        json=_body(account_id="U1234567"),
    )

    payload = response.get_json()
    assert response.status_code == 400
    assert payload["status"] == "rejected"
    assert "PAPER_ACCOUNT_MUST_BE_DU_SIMULATED" in payload["config_errors"]
    assert calls == []


@pytest.mark.parametrize(
    ("body", "expected_reason"),
    [
        ([], "request_body_must_be_a_json_object"),
        ("not-an-object", "request_body_must_be_a_json_object"),
        (
            {"unexpected_key": 1, **_body()},
            "unknown_request_keys",
        ),
        (
            {key: value for key, value in _body().items() if key != "ending_equity_usd"},
            "ending_equity_usd_required",
        ),
        (
            _body(frozen_paper_nav_usd=True),
            "frozen_paper_nav_usd_must_be_a_positive_number",
        ),
        (
            _body(settled_cash_usd=-1.0),
            "settled_cash_usd_must_be_a_non_negative_number",
        ),
        (
            _body(prior_regime_risk_on="true"),
            "prior_regime_risk_on_must_be_a_boolean",
        ),
        (
            _body(max_half_spread_bps=0.0),
            "max_half_spread_bps_must_be_within_bounds",
        ),
        (
            _body(current_shares={"QQQ": 1.5}),
            "current_shares_must_be_non_negative_integers",
        ),
        (
            _body(current_shares={"QQQ": -1}),
            "current_shares_must_be_non_negative_integers",
        ),
        (
            _body(prices_usd={**_prices(), "QQQ": -1.0}),
            "prices_usd_must_be_positive_finite_numbers",
        ),
        (
            _body(quotes={"QQQ": {"bid": 500.0}}),
            "quotes_must_contain_positive_finite_bid_and_ask",
        ),
        (
            _body(
                prior_hwm_state={
                    "equity_usd": 50_000.0,
                    "governed_hwm_usd": 50_000.0,
                    "external_reserve_h_usd": 10.0,
                }
            ),
            "external_reserve_h_must_be_zero",
        ),
    ],
)
def test_invalid_bodies_are_rejected(
    strategy_module_factory, monkeypatch, body, expected_reason
):
    module = strategy_module_factory(**_env())
    calls = _forbid_connect(monkeypatch, module)

    response = module.app.test_client().post("/v2-paper-dry-run", json=body)

    payload = response.get_json()
    assert response.status_code == 400
    assert payload["status"] == "rejected"
    assert payload["reason"] == expected_reason
    assert calls == []


def test_non_finite_numbers_and_malformed_json_are_rejected(
    strategy_module_factory, monkeypatch
):
    module = strategy_module_factory(**_env())
    calls = _forbid_connect(monkeypatch, module)
    client = module.app.test_client()

    nan_body = json.dumps(_body(spy_daily_closes=[float("nan")]))
    inf_body = json.dumps(_body(prices_usd={**_prices(), "QQQ": float("inf")}))
    cases = [
        client.post("/v2-paper-dry-run", data=nan_body, content_type="application/json"),
        client.post("/v2-paper-dry-run", data=inf_body, content_type="application/json"),
        client.post("/v2-paper-dry-run", data="{", content_type="application/json"),
        client.post("/v2-paper-dry-run", data="", content_type="application/json"),
    ]

    assert all(response.status_code == 400 for response in cases)
    assert all(response.get_json()["status"] == "rejected" for response in cases)
    assert calls == []


def test_valid_request_returns_ok_plan(strategy_module_factory, monkeypatch):
    module = strategy_module_factory(**_env())
    calls = _forbid_connect(monkeypatch, module)

    response = module.app.test_client().post("/v2-paper-dry-run", json=_body())

    payload = response.get_json()
    expected_keys = "schema status ok dry_run_only paper_enabled live_enabled orders_placed service_name max_half_spread_bps risk_tier spec_version spec_status spec_frozen spec_digest lambda_eff dd_eff dd_act risk_action target_weights whole_share_deviation_pp simplified_fallback_used v7_spread_tripped v7_spread_reasons order_intents_preview fail_closed_reasons".split()
    assert set(payload) == set(expected_keys)
    assert response.status_code == 200
    assert payload["schema"] == "qsl.ibkr.v2_paper_dry_run_response.v1"
    assert payload["status"] == "ok"
    assert payload["ok"] is True
    assert payload["dry_run_only"] is True
    assert payload["paper_enabled"] is False
    assert payload["live_enabled"] is False
    assert payload["orders_placed"] == 0
    assert payload["service_name"] == "ibkr-v2-paper-balanced"
    assert payload["risk_tier"] == "BALANCED_COMPOUNDING"
    assert payload["spec_status"] == "frozen"
    assert payload["spec_frozen"] is True
    assert payload["spec_version"].startswith("v2-s0")
    assert payload["spec_digest"]
    assert payload["lambda_eff"] > 0.0
    assert payload["dd_eff"] > 0.0
    assert payload["dd_act"] > 0.0
    assert payload["risk_action"] == "NORMAL"
    assert payload["target_weights"]
    assert payload["v7_spread_tripped"] is False
    assert payload["fail_closed_reasons"] == []
    assert payload["order_intents_preview"]
    assert all(
        set(intent) >= {"symbol", "side", "quantity", "order_type"}
        for intent in payload["order_intents_preview"]
    )
    assert calls == []


def test_valid_request_uses_env_service_name_and_explicit_account(
    strategy_module_factory, monkeypatch
):
    module = strategy_module_factory(
        **_env(IBKR_V2_PAPER_SERVICE_NAME="ibkr-v2-paper-env")
    )
    calls = _forbid_connect(monkeypatch, module)

    response = module.app.test_client().post(
        "/v2-paper-dry-run",
        json=_body(account_id=PAPER_ACCOUNT, prior_hwm_state={"equity_usd": 50_000.0, "governed_hwm_usd": 60_000.0}),
    )

    payload = response.get_json()
    assert response.status_code == 200
    assert payload["service_name"] == "ibkr-v2-paper-env"
    assert calls == []


def test_wide_quote_spread_blocks_the_plan(strategy_module_factory, monkeypatch):
    module = strategy_module_factory(**_env())
    calls = _forbid_connect(monkeypatch, module)

    response = module.app.test_client().post(
        "/v2-paper-dry-run",
        json=_body(quotes=_quotes(half_spread_bps=100.0)),
    )

    payload = response.get_json()
    assert response.status_code == 422
    assert payload["status"] == "blocked"
    assert payload["ok"] is False
    assert payload["v7_spread_tripped"] is True
    assert payload["orders_placed"] == 0
    assert payload["order_intents_preview"] == []
    assert any(
        reason.startswith("V7_ABNORMAL_SPREAD_")
        for reason in payload["v7_spread_reasons"]
    )
    assert calls == []


def test_unexpected_planner_failure_is_sanitized(
    strategy_module_factory, monkeypatch
):
    module = strategy_module_factory(**_env())
    calls = _forbid_connect(monkeypatch, module)

    def _boom(**_kwargs):
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(v2_paper_route, "plan_v2_paper_cycle", _boom)

    response = module.app.test_client().post("/v2-paper-dry-run", json=_body())

    assert response.status_code == 503
    assert response.get_json() == {
        "status": "error",
        "reason": "v2_paper_dry_run_failed",
    }
    assert "secret" not in response.get_data(as_text=True)
    assert calls == []


def test_openapi_style_response_numbers_are_finite(strategy_module_factory, monkeypatch):
    module = strategy_module_factory(**_env())
    _forbid_connect(monkeypatch, module)

    response = module.app.test_client().post("/v2-paper-dry-run", json=_body())

    payload = response.get_json()
    numeric = [
        payload["lambda_eff"],
        payload["dd_eff"],
        payload["dd_act"],
        payload["whole_share_deviation_pp"],
        *payload["target_weights"].values(),
    ]
    assert all(math.isfinite(value) for value in numeric)


def test_health_route_still_returns_ok(strategy_module_factory):
    module = strategy_module_factory(**_env())

    response = module.app.test_client().get("/health")

    assert response.status_code == 200
    assert response.get_data(as_text=True) == "OK"


@pytest.mark.parametrize(
    ("overrides", "expected_reason"),
    [
        ({"prior_hwm_state": None}, "prior_hwm_state_must_be_an_object"),
        ({"account_id": None}, "account_id_must_be_a_non_empty_string"),
        ({"settled_cash_usd": 10**309}, "settled_cash_usd_must_be_a_non_negative_number"),
    ],
)
def test_explicit_nulls_and_overflow_integers_rejected(
    strategy_module_factory, monkeypatch, overrides, expected_reason
):
    module = strategy_module_factory(**_env())
    calls = _forbid_connect(monkeypatch, module)
    body = _body(**overrides)

    response = module.app.test_client().post("/v2-paper-dry-run", json=body)

    assert response.status_code == 400
    assert response.get_json() == {"status": "rejected", "reason": expected_reason}
    assert calls == []


def test_crossed_quote_and_unknown_quote_key_rejected(strategy_module_factory, monkeypatch):
    module = strategy_module_factory(**_env())
    calls = _forbid_connect(monkeypatch, module)

    crossed = _body()
    crossed["quotes"]["QQQ"] = {"bid": 525.0, "ask": 520.0}
    res_crossed = module.app.test_client().post("/v2-paper-dry-run", json=crossed)
    assert res_crossed.status_code == 400
    assert res_crossed.get_json() == {"status": "rejected", "reason": "quotes_bid_cannot_exceed_ask"}

    extra_key = _body()
    extra_key["quotes"]["QQQ"] = {"bid": 520.0, "ask": 520.1, "extra": 1}
    res_extra = module.app.test_client().post("/v2-paper-dry-run", json=extra_key)
    assert res_extra.status_code == 400
    assert res_extra.get_json() == {"status": "rejected", "reason": "quotes_unknown_keys"}
    assert calls == []


def test_max_half_spread_override_bound_echo_and_never_executes(strategy_module_factory, monkeypatch):
    from interactive_brokers_platform.application import v2_paper_service

    module = strategy_module_factory(**_env())
    calls = _forbid_connect(monkeypatch, module)
    exec_calls: list[object] = []
    monkeypatch.setattr(
        v2_paper_service,
        "execute_v2_paper_cycle",
        lambda *args, **kwargs: exec_calls.append((args, kwargs)),
    )

    too_wide = module.app.test_client().post(
        "/v2-paper-dry-run", json=_body(max_half_spread_bps=501.0)
    )
    assert too_wide.status_code == 400
    assert too_wide.get_json() == {
        "status": "rejected",
        "reason": "max_half_spread_bps_must_be_within_bounds",
    }

    ok_override = module.app.test_client().post(
        "/v2-paper-dry-run", json=_body(max_half_spread_bps=40.0)
    )
    assert ok_override.status_code == 200
    assert ok_override.get_json()["max_half_spread_bps"] == 40.0

    hwm_extra = module.app.test_client().post(
        "/v2-paper-dry-run",
        json=_body(prior_hwm_state={"equity_usd": 50000.0, "governed_hwm_usd": 50000.0, "bad": 1}),
    )
    assert hwm_extra.status_code == 400
    assert hwm_extra.get_json() == {"status": "rejected", "reason": "prior_hwm_state_unknown_keys"}

    get_res = module.app.test_client().get("/v2-paper-dry-run")
    assert get_res.status_code == 405
    assert calls == []
    assert exec_calls == []


def test_resettable_dur_paper_account_id_accepted_while_non_paper_rejected(
    monkeypatch, strategy_module_factory
):
    from interactive_brokers_platform.application import (
        _v2_paper_config,
        isolated_paper_service_config,
        v2_pre_submit_guard,
    )

    dur_group = json.dumps(
        {
            "groups": {
                "default": {
                    "ib_gateway_instance_name": "127.0.0.1",
                    "ib_gateway_mode": "paper",
                    "ib_client_id": 1,
                    "account_ids": ["DUR000001"],
                }
            }
        }
    )
    module = strategy_module_factory(**_env(IB_ACCOUNT_GROUP_CONFIG_JSON=dur_group))
    calls = _forbid_connect(monkeypatch, module)

    ok_res = module.app.test_client().post("/v2-paper-dry-run", json=_body())
    assert ok_res.status_code == 200
    assert ok_res.get_json()["orders_placed"] == 0

    for bad_id in ("U00000003", "DUX000001", "DUR", "DU", "DU123A"):
        bad_res = module.app.test_client().post(
            "/v2-paper-dry-run", json=_body(account_id=bad_id)
        )
        assert bad_res.status_code == 400
        assert not _v2_paper_config._PAPER_ACCOUNT_RE.fullmatch(bad_id)
        assert not v2_pre_submit_guard._PAPER_ACCOUNT_RE.fullmatch(bad_id)
        assert not isolated_paper_service_config._PAPER_ACCOUNT_RE.fullmatch(bad_id)
    assert calls == []
