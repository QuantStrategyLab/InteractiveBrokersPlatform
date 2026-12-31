"""Offline Cloud Scheduler to paper Gateway tests."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
import sys
from types import SimpleNamespace

import pandas_market_calendars as pmc
import pytest
from quant_platform_kit.common import session_guarded_execution_port
from quant_platform_kit.risk import central_halt

from interactive_brokers_platform.application import v2_paper_autonomous_route as route
from interactive_brokers_platform.application import v2_paper_execute_route as execute
from interactive_brokers_platform.application import v2_pilot_probes
from interactive_brokers_platform.application.quote_sampler import QuoteSample
from tests.test_v2_autonomous_cycle import Claims, Store, PRICES
from tests.test_v2_paper_execute_route import PAPER_ACCOUNT, _env, _group, _target, _FakeIB, _RealLimitOrder

NOW = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)


class PaperIB(_FakeIB):
    def __init__(self):
        super().__init__()
        self.client = Mock()
        self.observers = []
        self.accountValueEvent = SimpleNamespace(connect=self.observers.append, disconnect=self.observers.remove)
        self.cash = 50000

    def reqAccountUpdates(self, account):
        self.update_cash(self.cash)

    def update_cash(self, amount, tag="SettledCash", **kwargs):
        for callback in self.observers:
            callback(SimpleNamespace(account=PAPER_ACCOUNT, currency="USD", tag=tag, value=amount, **kwargs))

    def reqPositions(self):
        assert self.RaiseRequestErrors and 0 < self.RequestTimeout <= 10
        return self.positions()

    def fills(self):
        return []

    def managedAccounts(self):
        return [PAPER_ACCOUNT]

    def reqAllOpenOrders(self):
        return []

    def accountSummary(self, account):
        return [SimpleNamespace(account=PAPER_ACCOUNT, currency="USD", tag=tag, value="50000")
                for tag in ("NetLiquidation", "SettledCash")]


def _post(module, **body):
    return module.app.test_client().post("/v2-paper-autonomous", json=body)


@pytest.fixture
def setup(strategy_module_factory, monkeypatch):
    def create(**overrides):
        env = _env(
            IBKR_V2_PAPER_AUTONOMOUS_ENABLED="true", IBKR_V2_PAPER_EXECUTE_ENABLED="false",
            IBKR_V2_PAPER_START="2026-12-01", IBKR_V2_PAPER_END="2027-01-05",
            IBKR_V2_PAPER_STATE_GCS_URI="gs://example-bucket/hwm.json",
            IBKR_V2_PAPER_CLAIM_GCS_PREFIX="gs://example-bucket/v2", IBKR_V2_PAPER_ALLOW_BOOTSTRAP="true",
        )
        module = strategy_module_factory(**{**env, **overrides})
        monkeypatch.setattr(session_guarded_execution_port, "datetime", datetime)
        monkeypatch.setitem(sys.modules, "pandas_market_calendars", pmc)
        monkeypatch.setattr(sys.modules["ib_insync"], "LimitOrder", _RealLimitOrder)
        ib, store, claims = PaperIB(), Store(), Claims()
        claims.has_prior_claim = lambda day: claims.claim is not None and claims.claim.signal_date < day
        monkeypatch.setattr(route, "GcsV2HwmStateStore", lambda _: store)
        monkeypatch.setattr(route, "GcsV2CycleClaimStore", lambda _: claims)
        monkeypatch.setattr(route, "_utc_now", lambda: NOW)
        monkeypatch.setattr(v2_pilot_probes, "_utc_now", lambda: route._utc_now())
        monkeypatch.setattr(execute, "_connect_ib", lambda *a, **kw: ib)
        monkeypatch.setattr(route, "load_halt_marker", lambda: central_halt.build_halt_marker(
            halted=False, reason="test", updated_at=route._utc_now()))
        monkeypatch.setattr(route, "fetch_quote_samples", lambda client, symbols, *, realtime_only: {
            s: QuoteSample(s, p, p * 1.0002, route._utc_now(), 10, 1) for s, p in PRICES.items()
        })
        monkeypatch.setattr(route, "_signal_inputs", lambda sessions: {
            "monthly_total_returns": {s: [0.01] * 12 for s in PRICES},
            "spy_daily_closes": [100.0] * 199 + [110.0],
        })
        return module, ib, store, claims

    return create


@pytest.mark.parametrize(("overrides", "reason"), [
    ({"IBKR_V2_PAPER_AUTONOMOUS_ENABLED": None}, "v2_paper_autonomous_disabled"),
    ({"IBKR_V2_PAPER_AUTONOMOUS_ENABLED": "yes"}, "v2_paper_autonomous_disabled"),
    ({"IBKR_V2_PAPER_EXECUTE_ENABLED": "true"}, "manual_execute_must_be_disabled"),
    ({"RUNTIME_TARGET_ENABLED": "true"}, "runtime_target_must_be_disabled"),
    ({"IB_ACCOUNT_GROUP_CONFIG_JSON": _group(mode="live")}, "paper_gateway_required"),
    ({"IB_GATEWAY_PORT": "4001"}, "paper_gateway_port_required"),
    ({"IBKR_CASH_ONLY_EXECUTION": "false"}, "cash_only_execution_required"),
    ({"RUNTIME_TARGET_JSON": _target(execution_mode="live", dry_run_only=False)}, "paper_runtime_target_required"),
    ({"IB_ACCOUNT_GROUP_CONFIG_JSON": _group(account="U00000003")}, "paper_account_binding_required"),
    ({"IBKR_V2_PAPER_END": "2026-11-30"}, "outside_paper_period"),
])
def test_refused_before_connect(setup, overrides, reason):
    module, ib, _, _ = setup(**overrides)
    response = _post(module)
    assert response.status_code == 403 and response.get_json()["reason"] == reason
    assert not ib.disconnected


def test_no_request_override_or_holiday_execution(setup, monkeypatch):
    module, ib, _, _ = setup()
    assert _post(module, dry_run=False).status_code == 400
    monkeypatch.setattr(route, "_utc_now", lambda: NOW.replace(day=25))
    assert _post(module).get_json()["status"] == "no_session"
    assert not ib.disconnected


def test_default_dry_run(setup, capsys):
    module, ib, store, claims = setup(IBKR_DRY_RUN_ONLY=None)
    data = _post(module).get_json()
    assert data["status"] == "dry_run_ok" and data["preview_intents"]
    assert "status=dry_run_ok orders=0" in capsys.readouterr().out
    assert data["live_enabled"] is False and data["orders_placed"] == 0
    assert not ib.placed and not store.saved and claims.claim is None


def test_month_end_limit_orders_only_to_bound_account_and_no_duplicate(setup, monkeypatch):
    module, ib, store, claims = setup()
    first = _post(module).get_json()
    assert first["status"] == "completed" and len(ib.placed) == first["orders_placed"] > 0
    assert store.state.last_signal_date == "2026-11-30"
    assert _post(module).get_json()["status"] == "already_completed"
    assert len(ib.placed) == first["orders_placed"]
    monkeypatch.setattr(route, "_utc_now", lambda: NOW.replace(day=2))
    second = _post(module).get_json()
    assert second["status"] == "completed" and second["orders_placed"] == 0
    assert len(claims.completed) == 2 and store.state.last_signal_date == "2026-12-01"
    assert all(o.account == PAPER_ACCOUNT and o.orderType == "LMT" and o.tif == "DAY" for _, o in ib.placed)


def test_account_halt_cash_and_heartbeat_fail_closed(setup, monkeypatch):
    module, ib, _, claims = setup()
    with monkeypatch.context() as patch:
        patch.setattr(route, "load_halt_marker", lambda: None)
        assert _post(module).status_code == 403 and not ib.disconnected
    with monkeypatch.context() as patch:
        patch.setattr(ib, "managedAccounts", lambda: ["U00000003"])
        assert _post(module).status_code == 403
    with monkeypatch.context() as patch:
        patch.setattr(ib, "accountSummary", lambda account: [])
        assert _post(module).status_code == 503
    with monkeypatch.context() as patch:
        patch.setattr(route, "fetch_quote_samples", lambda *args, **kwargs: {})
        assert _post(module).get_json()["reason"] == "invalid_quote"
    ib._fail_heartbeat = True
    assert _post(module).get_json()["reason"] == "broker_heartbeat_failed" and claims.claim is None
    monkeypatch.setattr(route, "_utc_now", lambda: NOW.replace(day=2))
    assert _post(module).status_code >= 400
    assert not ib.placed


def test_history_excludes_partial_month_and_requires_last_session(monkeypatch):
    sessions = route._sessions(NOW.replace(day=9))
    rows = [{"date": day, "adjClose": 200 if day.startswith("2026-12") else 100} for day in sessions]
    monkeypatch.setenv("TIINGO_API_KEY", "")
    monkeypatch.setattr(route.requests, "get", lambda *a, **kw: SimpleNamespace(status_code=200, json=lambda: rows))
    inputs = route._signal_inputs(sessions)
    assert inputs["monthly_total_returns"]["SPY"] == [0] * 12
    assert len(inputs["spy_daily_closes"]) == 200 and inputs["spy_daily_closes"][-1] == 200
    rows.pop(-2)
    with pytest.raises(ValueError, match="stale_history"):
        route._signal_inputs(sessions)


def test_ops_heartbeat_cannot_clear_halt_revive_expiry_or_change_authority():
    import json
    from scripts.v2_paper_marker_heartbeat import heartbeat

    marker = central_halt.build_halt_marker(
        halted=False, reason="paper", actor="owner-v2-paper-schedule",
        updated_at=NOW - timedelta(hours=1), expires_at=NOW + timedelta(days=2))
    blob = Mock(generation=11)
    for changes in ({"halted": True}, {"actor": "owner"}, {"expires_at": None},
                    {"expires_at": NOW.isoformat()}, {"updated_at": (NOW - timedelta(days=2)).isoformat()}):
        blob.download_as_bytes.return_value = json.dumps({**marker, **changes}).encode()
        with pytest.raises(ValueError):
            heartbeat(blob, NOW)
    blob.upload_from_string.assert_not_called()
    blob.download_as_bytes.return_value = json.dumps(marker).encode()
    heartbeat(blob, NOW)
    args, kwargs = blob.upload_from_string.call_args
    assert kwargs["if_generation_match"] == 11
    assert json.loads(args[0]) == {**marker, "updated_at": NOW.isoformat()}

@pytest.mark.parametrize("ack", ["PreSubmitted", "Submitted", "Filled", "Inactive", "Rejected", "PendingSubmit", "ApiPending"])
def test_waits_for_broker_ack_or_leaves_unresolved(setup, monkeypatch, ack):
    module, ib, store, claims = setup()
    place = ib.placeOrder
    pending = []

    def submit(contract, order):
        trade = place(contract, order)
        trade.orderStatus.status = "PendingSubmit"
        pending.append(trade)
        return trade

    def wait(timeout):
        assert 0 < timeout <= 10
        pending[-1].orderStatus.status = ack
        return ack not in ("PendingSubmit", "ApiPending")

    monkeypatch.setattr(ib, "placeOrder", submit)
    ib.waitOnUpdate = Mock(side_effect=wait)
    response = _post(module)
    assert ib.waitOnUpdate.call_count == len(ib.placed) > 0
    if ack in ("PreSubmitted", "Submitted", "Filled"):
        assert response.status_code == 200 and claims.claim.status == "completed"
    else:
        assert response.status_code == 422 and claims.claim.status == "in_flight"
        assert not store.saved and len(ib.placed) == 1
        assert _post(module).get_json()["status"] == "recovery_required"
        assert len(ib.placed) == 1


@pytest.mark.parametrize("bootstrap", ["true", "false"])
def test_new_start_cannot_skip_previous_in_flight(setup, monkeypatch, bootstrap):
    module, ib, store, claims = setup()
    assert _post(module).status_code == 200
    claims.claim = replace(claims.claim, status="in_flight")
    monkeypatch.setenv("IBKR_V2_PAPER_START", "2026-12-02")
    monkeypatch.setenv("IBKR_V2_PAPER_ALLOW_BOOTSTRAP", bootstrap)
    monkeypatch.setattr(route, "_utc_now", lambda: NOW.replace(day=2))
    ib.placed.clear()
    assert _post(module).get_json()["reason"] == "previous_cycle_unresolved"
    assert not ib.placed and len(store.saved) == 1


@pytest.mark.parametrize("failure", ["stale", "missing", "timeout", "positions_timeout", "positions_missing", "positions_stale"])
def test_refresh_failure_prevents_planning(setup, monkeypatch, failure):
    module, ib, store, claims = setup()
    if failure == "stale":
        ib.reqAccountUpdates = lambda _: ib.update_cash(50000, stale=True)
    elif failure == "missing":
        ib.reqAccountUpdates = lambda _: None
    elif failure == "timeout":
        ib.reqAccountUpdates = Mock(side_effect=TimeoutError)
    elif failure == "positions_timeout":
        ib.reqPositions = Mock(side_effect=TimeoutError)
    elif failure == "positions_missing":
        ib.reqPositions = lambda: None
    else:
        row = SimpleNamespace(account=PAPER_ACCOUNT, position=2, observed_at=NOW - timedelta(days=1),
                              contract=SimpleNamespace(symbol="SPY", secType="STK"))
        ib.positions = lambda: [row]
    planner = Mock()
    monkeypatch.setattr(route, "run_autonomous_v2_cycle", planner)
    assert _post(module).status_code >= 400
    planner.assert_not_called()
    assert not ib.placed and not store.saved and claims.claim is None and not ib.observers


@pytest.mark.parametrize("phase", ["refresh", "qualify", "dated", "expiry"])
def test_cash_drop_or_expiry_stops_claimed_order(setup, monkeypatch, phase):
    module, ib, store, claims = setup()
    if phase == "refresh":
        values = iter([50000, 1])
        ib.reqAccountUpdates = lambda _: ib.update_cash(next(values))
    else:
        if phase == "dated":
            ib.reqAccountUpdates = lambda _: ib.update_cash("20261201:50000", tag="SettledCashByDate")

        def qualify(contract):
            if phase == "qualify":
                ib.update_cash(1)
                ib.update_cash(50000)
            elif phase == "dated":
                ib.update_cash(1, tag="$LEDGER-CashBalance")
            else:
                from interactive_brokers_platform.application import _execution_account_state as state
                monkeypatch.setattr(state, "SETTLED_CASH_MAX_AGE_SECONDS", 0)
            return [contract]
        ib.qualifyContracts = qualify
    assert _post(module).status_code == 422
    assert claims.claim.status == "in_flight" and not store.saved and not ib.placed and not ib.observers


@pytest.mark.parametrize("kind", [2, 3, 4, None, 99])
def test_only_realtime_quotes_allowed(setup, monkeypatch, kind):
    module, ib, _, claims = setup()
    samples = route.fetch_quote_samples(ib, route._SYMBOLS, realtime_only=True)
    samples["SPY"] = replace(samples["SPY"], market_data_type=kind)
    monkeypatch.setattr(route, "fetch_quote_samples", lambda *args, **kwargs: samples)
    assert _post(module).get_json()["reason"] == "invalid_quote"
    assert not ib.placed and claims.claim is None


def test_midmonth_bootstrap_no_orders_or_regime_change_and_checks_heartbeat(setup, monkeypatch):
    module, ib, store, claims = setup(IBKR_V2_PAPER_START="2026-12-09")
    monkeypatch.setattr(route, "_utc_now", lambda: NOW.replace(day=9))
    monkeypatch.setattr(route, "_signal_inputs", Mock(side_effect=AssertionError))
    first = _post(module).get_json()
    assert first["status"] == "completed" and first["orders_placed"] == 0
    assert store.state.last_signal_date == "2026-12-08" and store.state.prior_regime_risk_on
    assert claims.claim.planned_orders_count == 0 and not ib.placed
    assert _post(module).get_json()["status"] == "already_completed"
    monkeypatch.setattr(route, "_utc_now", lambda: NOW.replace(day=10))
    ib._fail_heartbeat = True
    assert _post(module).status_code >= 400
    assert len(store.saved) == 1 and not ib.placed


def test_missing_hwm_does_not_override_prior_claim(setup):
    module, ib, store, claims = setup()
    claims.acquire_claim("2026-11-27", intent_digest="a" * 64, planned_orders_count=1, now=lambda: NOW)
    assert _post(module).get_json()["reason"] == "previous_cycle_unresolved"
    assert not ib.placed and not store.saved


def test_owner_alignment_requires_confirmation_and_preserves_orders_and_risk():
    from scripts.v2_paper_resolve import resolve
    from tests.test_v2_paper_state_store import _claims, _hwm
    from interactive_brokers_platform.application.v2_autonomous_cycle import _probe_scaling_state

    states, bucket = _hwm()
    claims, _ = _claims(bucket)
    bucket.list_blobs = lambda **kwargs: (k for k in bucket.rows if k.startswith(kwargs["prefix"])
                                          and k < kwargs["end_offset"])

    def repair(signal, count=0, confirmed=True):
        resolve(states, claims, signal, count, confirmed=confirmed, now=lambda: NOW.replace(day=9), bootstrap_nav=50000)

    with pytest.raises(ValueError, match="confirmation"):
        repair("2026-12-03", confirmed=False)
    assert not bucket.rows
    repair("2026-12-03")
    assert claims.load_claim("2026-12-03")[0].status == "resolved_by_owner"
    before = _probe_scaling_state(states, None)[0]
    assert before is not None
    with pytest.raises(ValueError, match="nonconsecutive"):
        repair("2026-12-07")
    claims.acquire_claim("2026-12-04", intent_digest="a"*64, planned_orders_count=2, now=lambda: NOW)
    repair("2026-12-04", 1)
    claim, _ = claims.load_claim("2026-12-04")
    assert (claim.status, claim.intent_digest, claim.orders_placed) == ("resolved_by_owner", "a"*64, 1)
    assert states.load()[0].last_signal_date == "2026-12-04"
    after, _, signal, _ = _probe_scaling_state(states, None)
    assert after == before and signal == "2026-12-04"
    with pytest.raises(ValueError, match="terminal"):
        repair("2026-12-04")
    repair("2026-12-07")
    assert claims.load_claim("2026-12-07")[0].planned_orders_count == 0
