"""Offline tests for the standalone autonomous V2 paper cycle orchestrator."""
from __future__ import annotations
import ast
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest
from quant_platform_kit.common.models import ExecutionReport
from quant_platform_kit.risk.broker_heartbeat import HEARTBEAT_SCHEMA
from quant_platform_kit.risk.capital_scaling import CapitalScalingState
from quant_platform_kit.risk.central_halt import build_halt_marker
from interactive_brokers_platform.application.v2_autonomous_cycle import (
    AutonomousV2CycleConfig, run_autonomous_v2_cycle)
from interactive_brokers_platform.application.v2_paper_service import V2QuoteSnapshot
from interactive_brokers_platform.application.v2_paper_state_store import (
    ClaimAcquisitionResult, V2CycleClaim, V2PersistedState, V2StateStoreError)
from interactive_brokers_platform.application.v2_pre_submit_guard import PaperPositionSnapshot

NOW = datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)
DATE, ACCOUNT = "2026-12-09", "DU0000001"
RETURNS = {s: [v] * 12 for s, v in {"QQQ": .03, "SPY": .01, "XLK": .04, "IEF": .005, "GLD": 0.0, "SHY": .001}.items()}
PRICES = {"QLD": 105.0, "QQQ": 520.0, "GLD": 245.0, "XLK": 235.0, "SCHD": 28.0, "SHY": 82.0, "SPY": 500.0, "IEF": 80.0}
QUOTES = {s: V2QuoteSnapshot(s, p, p * 1.0002) for s, p in PRICES.items()}


@pytest.fixture(autouse=True)
def _restore_session_guard_datetime(monkeypatch):
    from quant_platform_kit.common import session_guarded_execution_port as guard
    monkeypatch.setattr(guard, "datetime", datetime)


def _stamp(): return NOW.isoformat().replace("+00:00", "Z")


class Store:
    def __init__(self):
        self.state = V2PersistedState(50000.0, 50000.0, 50000.0); self.generation, self.saved = 0, []
    def load_or_bootstrap(self, *, frozen_nav_usd, allow_bootstrap=False):
        if self.generation == 0:
            if not allow_bootstrap: raise V2StateStoreError("v2_state_not_found")
            self.state = V2PersistedState(frozen_nav_usd, frozen_nav_usd, frozen_nav_usd)
        return self.state, self.generation
    def save_optimistic(self, state, *, if_generation_match):
        if if_generation_match != self.generation: raise V2StateStoreError("v2_state_concurrency_conflict")
        self.saved.append((state, if_generation_match)); self.state = state
        self.generation += 1; return self.generation


class Claims:
    def __init__(self): self.claim, self.generation, self.completed = None, 0, []
    def load_claim(self, signal_date):
        if self.claim is None or self.claim.signal_date != signal_date: raise V2StateStoreError("v2_state_not_found")
        return self.claim, self.generation
    def acquire_claim(self, signal_date, *, intent_digest, planned_orders_count, now):
        if self.claim is not None and self.claim.signal_date == signal_date:
            outcome = "already_completed" if self.claim.status == "completed" else "recovery_required"
            return ClaimAcquisitionResult(outcome, self.claim, self.generation)
        self.claim = V2CycleClaim(signal_date, "in_flight", intent_digest, planned_orders_count, _stamp(), _stamp())
        self.generation = 1; return ClaimAcquisitionResult("acquired", self.claim, 1)
    def mark_completed(self, claim, *, generation, orders_placed, now):
        self.claim = replace(claim, status="completed", orders_placed=orders_placed, updated_at=_stamp())
        self.completed.append((generation, orders_placed)); self.generation += 1; return self.claim, self.generation


class Delegate:
    def __init__(self): self.orders = []
    def submit_order(self, order):
        self.orders.append(order)
        return ExecutionReport(order.symbol, order.side, order.quantity, "submitted", broker_order_id=f"o{len(self.orders)}")


def config(**kw):
    return AutonomousV2CycleConfig(**{"service_name": "ibkr-v2-paper-autonomous", "account_id": ACCOUNT,
                                     "signal_date": DATE, "frozen_paper_nav_usd": 50000.0, "allow_bootstrap": True, **kw})


def market(): return {"monthly_total_returns": RETURNS, "spy_daily_closes": [100.0] * 199 + [110.0], "prices_usd": PRICES, "quotes": QUOTES}


def broker(equity=50000.0, working=False):
    return {"ending_equity_usd": equity, "settled_cash_usd": equity, "current_shares": {},
            "position_snapshot": PaperPositionSnapshot(observed_at=NOW, positions={}), "has_working_orders": working}


def recovery(): return {"broker_open_orders": [{}], "broker_executions": [{}], "broker_positions": {"QLD": 1.0}, "settled_cash_usd": 10.0}


def marker(halted=False): return build_halt_marker(halted=halted, reason="TEST_HALT" if halted else "CLEAR", updated_at=NOW - timedelta(minutes=1))


def heartbeats():
    obs = (NOW - timedelta(seconds=10)).isoformat().replace("+00:00", "Z")
    return [{"schema": HEARTBEAT_SCHEMA, "source": s, "status": "ok", "observed_at": obs, "latency_ms": 10.0}
            for s in ("ibkr_gateway", "market_data", "vps_probe")]


def run(*, cfg=None, store=None, claims=None, state=None, delegate=None, provider=None, inspector=None, halt=False,
        state_store=None, owner_confirmed=False, use_default_delegate=True, prior_scaling_state=None, scaling_state_store=None):
    return run_autonomous_v2_cycle(
        cfg or config(), state_store=state_store or store or Store(), claim_store=claims or Claims(),
        market_data_loader=provider or market, broker_state_loader=lambda: state or broker(),
        broker_recovery_inspector=inspector or recovery, halt_marker_loader=lambda: marker(halt),
        heartbeat_loader=heartbeats, delegate=(delegate if not use_default_delegate else (delegate or Delegate())),
        now=lambda: NOW, owner_confirmed=owner_confirmed,
        prior_scaling_state=prior_scaling_state, scaling_state_store=scaling_state_store)


def test_config_invariants_and_dry_run_never_claim():
    safety = {"live_enabled": False, "pilot_live_enabled": False, "kelly_enabled": False, "stop_loss_return_enabled": False,
              "external_reserve_h_usd": 0.0, "whole_share_only": True, "margin_enabled": False, "options_enabled": False, "futures_enabled": False}
    for tier in ("BALANCED_COMPOUNDING", "GROWTH_COMPOUNDING"):
        cfg = config(risk_tier=tier); assert cfg.risk_tier == tier and cfg.safety_invariants == safety
    assert config(account_id="DUR123").account_id == "DUR123"
    for bad in ({"account_id": "DU"}, {"service_name": "ibkr-live"}, {"signal_date": "2026-1-2"}, {"risk_tier": "CAPITAL_PRESERVATION"},
                {"frozen_paper_nav_usd": 0.0}, {"order_type": "stop"}, {"dry_run_only": "no"}):
        with pytest.raises(ValueError): config(**bad)
    for cfg, state in ((config(), broker()), (config(risk_tier="GROWTH_COMPOUNDING", frozen_paper_nav_usd=3000.0), broker(3000.0))):
        store, claims = Store(), Claims(); res = run(cfg=cfg, store=store, claims=claims, state=state)
        assert res.status == "dry_run_ok" and res.orders_placed == 0 and res.preview_intents and not store.saved and claims.claim is None
    assert run(cfg=config(risk_tier="GROWTH_COMPOUNDING", frozen_paper_nav_usd=3000.0), state=broker(3000.0)).plan.used_simplified_fallback is True


def test_full_live_cycle_crash_recovery_halt_sanitization_and_ast():
    store, claims, delegate = Store(), Claims(), Delegate()
    first = run(cfg=config(dry_run_only=False), store=store, claims=claims, delegate=delegate)
    assert first.status == "completed" and first.orders_placed == len(delegate.orders) > 0
    assert first.execution.submitted_reports[0].raw_payload is None and len(store.saved) == 1 and len(claims.completed) == 1
    second = run(cfg=config(dry_run_only=False), store=store, claims=claims, delegate=delegate)
    assert second.status == "already_completed" and second.orders_placed == 0 and len(delegate.orders) == first.orders_placed
    crash_claims, crash_del = Claims(), Delegate()
    class Crash:
        def acquire_claim(self, *a, **kw): return crash_claims.acquire_claim(*a, **kw)
        def mark_completed(self, *a, **kw): raise RuntimeError("container-secret")
    crashed = run(cfg=config(dry_run_only=False), store=Store(), claims=Crash(), delegate=crash_del)
    assert crashed.status == "execution_incomplete" and crash_del.orders and "container-secret" not in repr(crashed)
    awaited, calls = Delegate(), []
    retry = run(cfg=config(dry_run_only=False), store=Store(), claims=crash_claims, delegate=awaited, inspector=lambda: (calls.append(1) or recovery()))
    assert retry.status == "recovery_required" and retry.recovery_receipt["duplicate_submission_blocked"] is True and calls and awaited.orders == []
    halt_claims, halt_del = Claims(), Delegate()
    halted = run(cfg=config(dry_run_only=False), store=Store(), claims=halt_claims, delegate=halt_del, halt=True)
    assert halted.status == "blocked" and halted.orders_placed == 0 and halt_del.orders == [] and halt_claims.claim.status == "in_flight"
    class Broken:
        def load_or_bootstrap(self, **kw): raise V2StateStoreError("v2_state_corrupt")
    assert run(state_store=Broken()).reason_code == "v2_state_corrupt"
    err = run(provider=lambda: (_ for _ in ()).throw(RuntimeError("provider-secret-token")))
    assert err.reason_code == "provider_inputs_unavailable" and "provider-secret-token" not in repr(err)
    src = (Path(__file__).resolve().parents[1] / "src/interactive_brokers_platform/application/v2_autonomous_cycle.py").read_text(encoding="utf-8")
    assert all(tok not in src.lower() for tok in ("console_worker", "daily_digest", "ai_sentinel"))
    roots = {n.module.split(".")[0] for n in ast.walk(ast.parse(src)) if isinstance(n, ast.ImportFrom) and n.module}
    roots |= {a.name.split(".")[0] for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Import) for a in n.names}
    assert not ({"console_worker", "daily_digest", "ai_sentinel"} & roots)


def test_scaling_hold_store_consistency_explicit_prior_and_all_rework_guards():
    store = Store()
    c1 = run(cfg=config(dry_run_only=False), store=store, claims=Claims(), state=broker(30000.0))
    assert c1.status == "completed" and c1.plan.scaling_decision.state.hold is True and c1.orders_placed == 0
    d2 = Delegate()
    c2 = run(cfg=config(dry_run_only=False, signal_date="2026-12-10"), store=store, claims=Claims(), state=broker(49000.0), delegate=d2)
    assert c2.plan.scaling_decision.state.hold is True and c2.orders_placed == 0 and d2.orders == []
    # Explicit prior_scaling_state on existing generation-checked stores avoids 412 conflicts and still detects torn state.
    class ScalingStore:
        def __init__(self): self.s, self.gen = None, 0
        def load(self):
            if self.s is None: raise V2StateStoreError("v2_state_not_found")
            return self.s, self.gen
        def save_optimistic(self, s, *, if_generation_match):
            if if_generation_match != self.gen: raise V2StateStoreError("v2_state_concurrency_conflict")
            self.s = s; self.gen += 1; return self.gen
    sc_store = ScalingStore()
    c3a = run(cfg=config(dry_run_only=False, signal_date="2026-12-11"), store=store, claims=Claims(), state=broker(49000.0),
              owner_confirmed=True, prior_scaling_state=c2.plan.scaling_decision.state, scaling_state_store=sc_store)
    assert c3a.status == "completed" and sc_store.gen == 1
    d3 = Delegate()
    c3 = run(cfg=config(dry_run_only=False, signal_date="2026-12-12"), store=store, claims=Claims(), state=broker(49000.0),
             delegate=d3, owner_confirmed=True, prior_scaling_state=c3a.plan.scaling_decision.state, scaling_state_store=sc_store)
    assert c3.status == "completed" and c3.orders_placed > 0 and d3.orders and sc_store.gen == 2
    # Torn write with injected scaling_state_store also fails closed even when explicit prior_scaling_state is passed.
    orig_save_inj = store.save_optimistic
    store.save_optimistic = lambda *a, **kw: (_ for _ in ()).throw(V2StateStoreError("v2_state_store_unavailable"))
    assert run(cfg=config(dry_run_only=False, signal_date="2026-12-13"), store=store, claims=Claims(),
               state=broker(30000.0), scaling_state_store=sc_store).status == "execution_incomplete"
    store.save_optimistic = orig_save_inj
    d3b = Delegate()
    class FreshHandle:
        def load(self): return sc_store.load()
        def save_optimistic(self, s, *, if_generation_match): return sc_store.save_optimistic(s, if_generation_match=if_generation_match)
    c3b = run(cfg=config(dry_run_only=False, signal_date="2026-12-14"), store=store, claims=Claims(), state=broker(49000.0),
              delegate=d3b, prior_scaling_state=c3.plan.scaling_decision.state, scaling_state_store=FreshHandle())
    assert c3b.status == "blocked" and c3b.reason_code == "v2_state_corrupt" and d3b.orders == []
    c3c = run(cfg=config(dry_run_only=False, signal_date="2026-12-14"), store=store, claims=Claims(), state=broker(49000.0),
              delegate=d3b, prior_scaling_state=c3.plan.scaling_decision.state, scaling_state_store=sc_store)
    assert c3c.status == "blocked" and c3c.reason_code == "v2_state_corrupt" and d3b.orders == []
    # Missing scaling state from injected scaling_state_store fails closed when persisted history exists.
    class EmptyScalingStore:
        def load(self): return None, 0
        def save_optimistic(self, s, *, if_generation_match): return if_generation_match + 1
    d4 = Delegate()
    c4 = run(cfg=config(dry_run_only=False, signal_date="2026-12-15"), store=store, claims=Claims(),
             state=broker(49000.0), delegate=d4, scaling_state_store=EmptyScalingStore())
    assert c4.status == "blocked" and c4.reason_code == "v2_state_not_found" and d4.orders == []
    # Torn write where HWM stays at Dec 9 while scaling moved to Dec 10 fails closed on Dec 11.
    torn_store = Store()
    run(cfg=config(dry_run_only=False, signal_date="2026-12-09"), store=torn_store, claims=Claims(), state=broker(50000.0))
    orig_save = torn_store.save_optimistic
    torn_store.save_optimistic = lambda *a, **kw: (_ for _ in ()).throw(V2StateStoreError("v2_state_store_unavailable"))
    res_torn = run(cfg=config(dry_run_only=False, signal_date="2026-12-10"), store=torn_store, claims=Claims(), state=broker(30000.0))
    assert res_torn.status == "execution_incomplete"
    torn_store.save_optimistic = orig_save
    d5 = Delegate()
    res_after = run(cfg=config(dry_run_only=False, signal_date="2026-12-11"), store=torn_store, claims=Claims(), state=broker(49000.0), delegate=d5)
    assert res_after.status == "blocked" and res_after.reason_code == "v2_state_corrupt" and d5.orders == []
    # Missing has_working_orders, PreSubmitted partial crash, uncertain unknown status + None raw_payload, generators, missing delegate.
    bad_state = broker(); del bad_state["has_working_orders"]
    assert run(cfg=config(dry_run_only=False), state=bad_state).status == "blocked"
    claims, calls = Claims(), []
    class PreSubCrash:
        def __init__(self): self.orders = []
        def submit_order(self, order):
            if self.orders: raise RuntimeError("mid-loop-boom")
            self.orders.append(order)
            return ExecutionReport(order.symbol, order.side, order.quantity, "PreSubmitted", broker_order_id="o1", raw_payload={"err": "secret-raw"})
    res_part = run(cfg=config(dry_run_only=False), store=Store(), claims=claims, delegate=PreSubCrash())
    assert res_part.status == "execution_incomplete" and res_part.orders_placed == 1
    res_rec = run(cfg=config(dry_run_only=False), store=Store(), claims=claims, state=broker(working=True), inspector=lambda: (calls.append(1) or recovery()))
    assert res_rec.status == "recovery_required" and calls == [1] and res_rec.recovery_receipt["duplicate_submission_blocked"] is True
    class UnknownPort:
        def submit_order(self, o): return ExecutionReport(o.symbol, o.side, o.quantity, "unknown", broker_order_id="o9", raw_payload={"v": "vendor-secret-text"})
    res_unk = run(cfg=config(dry_run_only=False), delegate=UnknownPort())
    assert res_unk.status == "execution_incomplete" and res_unk.execution.rejected_reports[0].raw_payload is None and "vendor-secret-text" not in repr(res_unk)
    iter_claims, iter_del = Claims(), Delegate()
    res_iter = run(cfg=config(dry_run_only=False), claims=iter_claims, delegate=iter_del, provider=lambda: {
        "monthly_total_returns": {k: (x for x in v) for k, v in RETURNS.items()},
        "spy_daily_closes": (p for p in ([100.0] * 199 + [110.0])), "prices_usd": PRICES, "quotes": QUOTES})
    assert res_iter.status == "completed" and res_iter.orders_placed == len(iter_del.orders) > 0
    dep_claims = Claims()
    assert run(cfg=config(dry_run_only=False), claims=dep_claims, delegate=None, use_default_delegate=False).status == "blocked" and dep_claims.claim is None
    assert CapitalScalingState is not None
