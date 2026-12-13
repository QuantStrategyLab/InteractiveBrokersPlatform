"""Strict pilot integration with synthetic protected documents, object stores and IB."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from importlib.metadata import version
from io import BytesIO
from functools import cache
import json
from types import SimpleNamespace

import pytest
from quant_platform_kit.common import session_guarded_execution_port as sessions
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common.execution_state import AccountSubmissionSession, ExecutionMarkerStore
from quant_platform_kit.common.models import OrderIntent
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard
from quant_platform_kit.common.runtime_control_client import PilotControlPermit, PilotControlRejected
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardRejected
from quant_platform_kit.risk.fuse_readback_store import PilotFuseRejected, PilotFuseSource

from interactive_brokers_platform.application.v2_pilot_live_factory import PilotPlan, PilotRuntime, build_pilot_cycle
from interactive_brokers_platform.application.v2_pilot_market import BrokerQuote
from interactive_brokers_platform.application.v2_pilot_rehearsal import PaperApproval, PaperIdentity, PilotNamespace
from interactive_brokers_platform.application.v2_pre_submit_guard import V2PreSubmitGuardConfig
from interactive_brokers_platform.entrypoints.v2_pilot_live import run_pilot_live
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests.test_v2_pilot_config import ACCOUNT, BINDING, CAP, LIMITS, NOW
from tests.test_v2_pilot_facts import DAY, PRIOR, FakeIB, fill, report, trade
from tests.test_v2_pilot_rehearsal import PAPER_GUARD_MISMATCHES, PAPER_IDENTITY_MISMATCHES
from tests.test_v2_pre_submit_guard import (
    PILOT_ACCOUNT, PILOT_STATE_URI, _FakeGcsClient, _clear_marker, _healthy_observations, _normal_decision,
)


cached_session = cache(sessions.resolve_market_session)


class Objects(dict):
    def list(self, prefix):
        return [key for key in self if key.startswith(prefix)]

    def exists(self, key):
        return key in self

    def read_text(self, key):
        return self[key]

    def create_text(self, key, value, content_type):
        if key in self:
            return False
        self[key] = value
        return True


class TradingIB(FakeIB):
    RequestTimeout = 3
    client = SimpleNamespace(clientId=1)
    now = NOW
    skew = 0
    qualified = 0

    def __init__(self, account):
        super().__init__()
        self.accounts = [account]
        for row in self.values.values():
            row.account = account
        self.writes = []
        self.on_qualify = lambda: None

    def reqExecutions(self, request):
        assert request.acctCode == self.accounts[0]
        return self.executions

    def reqCurrentTime(self):
        return self.now + timedelta(seconds=self.skew)

    def qualifyContracts(self, contract):
        self.qualified += 1
        contract.conId = 1
        self.confirmed_contract = contract
        self.on_qualify()
        return [contract]

    def placeOrder(self, contract, order):
        self.writes.append((contract, order))
        order.clientId = self.client.clientId
        order.orderId = 7
        return SimpleNamespace(order=order, orderStatus=SimpleNamespace(status="Submitted", filled=0))

    def reqCompletedOrders(self, apiOnly):
        assert not apiOnly and self.RaiseRequestErrors
        return []

    def trades(self):
        return []


class Harness:
    def __init__(self, monkeypatch, *, paper=False):
        self.objects = Objects()
        monkeypatch.setattr(sessions, "resolve_market_session", cached_session)
        monkeypatch.setattr("interactive_brokers_platform.application.v2_pilot_market.resolve_market_session",
                            cached_session)
        client = _FakeGcsClient()
        monkeypatch.setattr(ExecutionMarkerStore, "_object_store", lambda _: self.objects)
        monkeypatch.setattr(GcsPilotCapStateStore, "_get_client", lambda _: client)
        monkeypatch.setattr("urllib.request.build_opener", lambda *_: self)
        mode, account = ("paper", ACCOUNT) if paper else ("live", PILOT_ACCOUNT)
        self.ib = ib = TradingIB(account)
        self.ns = ns = PilotNamespace(mode, account, mode + "-switch", "gs://synthetic-test/" + mode,
                                     PILOT_STATE_URI, mode + "-stop")
        self.target = "ibkr/synthetic"
        self.tier = LIMITS["risk_tier"]
        self.identity = PaperIdentity(ns, BINDING.account_key, self.target, mode, mode, not paper, not paper)
        calendar = version("pandas_market_calendars")
        fuse_uri = "gs://synthetic-test/" + mode + "/fuse"
        limits = LIMITS | dict(target_id=self.target, calendar_version=calendar, fuse_source=fuse_uri)
        self.docs = {"pilot-live-cap.v1": CAP, "pilot-execution-limits.v1": json.dumps(limits)}
        self.fuse = dict(
            account_key=BINDING.account_key, broker="ibkr", strategy_id=BINDING.strategy_id,
            strategy_spec_digest=BINDING.spec_digest, trade_date=DAY.isoformat(),
            generated_at=(NOW - timedelta(seconds=5)).isoformat(), valid_until=(NOW + timedelta(seconds=60)).isoformat(),
            calendar_version=calendar, spec_digest="test-spec", producer_version="test-producer",
            enforcement_mode="enforce", loss_breakers_armed=True,
            readback=dict(trade_date=DAY.isoformat(), session_allowed=True, session_state="regular",
                          fuse_latched=False, fuse_level="L0", blocks_orders=False, blocks_eligibility=False,
                          calendar_version=calendar, spec_digest="test-spec"),
        )
        self.control = dict(
            strategy_profile=BINDING.strategy_id, risk_tier=self.tier, found=True, trading_enabled=True,
            halted=False, observation_role="active", execution_mode="live", source="durable_object",
            role_source="account_observation_role", revision=1, risk_revision=1, stop_revision=1,
            updated_at=(NOW - timedelta(seconds=30)).isoformat(),
        )
        self.reads = 0
        self.timeout = False
        self.on_control = lambda: None
        self.halt = _clear_marker()
        self.heartbeats = _healthy_observations()
        self.quote = BrokerQuote("QLD", "USD", "STK", "feed", 1, 49.99, 50., NOW, 50., NOW)
        self.order = OrderIntent("QLD", "buy", 2, "limit", 50, "DAY", account)
        weights = {"QLD": Decimal("0.1")}
        self.plan = PilotPlan(weights, weights, True, (), (self.order,))
        flex = report()
        self.runtime = PilotRuntime(
            guard=V2PreSubmitGuardConfig("paper" if paper else "pilot_live", "pilot-" + mode, account,
                                         pilot_live_enabled=not paper, paper_enabled=paper),
            namespace=ns, binding=BINDING, accounts_by_key={BINDING.account_key: account},
            target_id=self.target, approval_id=LIMITS["approval_id"], risk_tier=self.tier,
            release=dict(attestation_state="self_attested", release_id="test", strategy_release={"version": "test"}),
            read_document=self.docs.__getitem__, ib=ib, read_identity=lambda: self.identity,
            baseline=replace(PRIOR, account_id=account),
            read_flex=lambda: replace(flex, content=flex.content.replace(ACCOUNT.encode(), account.encode())),
            read_order_keys=dict, read_quote=lambda _: self.quote, read_halt=lambda: self.halt,
            read_heartbeats=lambda: self.heartbeats, read_scaling=_normal_decision, plan=lambda *_: self.plan,
            fuse=PilotFuseSource(fuse_uri, lambda *_: json.dumps(self.fuse).encode(), "test-spec",
                                 calendar, "test-producer", "regular", 120),
            max_observation_gap=timedelta(minutes=2), now=lambda: sessions.datetime.fromisoformat(ib.now.isoformat()), monotonic=lambda: ib.now.timestamp(),
            control_env=None if paper else {
                "RUNTIME_CONTROL_CONFIG_ENDPOINT": "https://control.invalid/api/internal/runtime-control-config",
                "RUNTIME_CONTROL_CONFIG_READ_TOKEN": "<test>", "RUNTIME_CONTROL_ACCOUNT_KEY": BINDING.account_key,
            },
            paper_permit=self.paper_permit if paper else None,
            live_namespace=PilotNamespace("other", "other-account", "other-switch", "other-marker",
                                          "other-cap", "other-stop") if paper else None,
        )

        if paper:
            approval = PaperApproval(ns, self.runtime.approved().limits, "pilot-paper")
            self.runtime = replace(self.runtime, paper_approval=approval)

    def open(self, req, timeout):
        self.reads += 1
        if self.timeout:
            raise TimeoutError()
        payload = dict(schema_version="qsl.pilot_runtime_control.v1", configured=True, ok=True,
                       platform="ibkr", account=BINDING.account_key, target_id=self.target, control=self.control,
                       as_of=(self.ib.now + timedelta(milliseconds=self.reads)).isoformat())
        self.on_control()
        response = BytesIO(json.dumps(payload).encode())
        setattr(response, "status", 200)
        setattr(response, "geturl", lambda: req.full_url)
        setattr(response, "headers", {"Cache-Control": "private, no-store"})
        return response

    def paper_permit(self):
        return PilotControlPermit("ibkr", BINDING.account_key, self.target, BINDING.strategy_id,
                                  self.tier, 1, 1, int(self.control["stop_revision"]), self.ib.now, NOW)

    def initialize(self):
        cycle = build_pilot_cycle(self.runtime)
        session = AccountSubmissionSession(
            cycle.store, broker="ibkr", account_id=self.ns.account_id, owner_id=BINDING.strategy_id,
            profile=BINDING.strategy_id, intent_id="a" * 64, release_id=cycle.release_id,
        )
        self.risk = PilotReservationGuard(
            session=session, limits=cycle.limits, load_record=lambda: CAP, state_store=cycle.cap,
            max_observation_gap=self.runtime.max_observation_gap, now=self.runtime.now,
        )
        result = self.risk.initialize(approval_id=cycle.limits.approval_id, facts=cycle.snapshot().risk)
        assert not result.reasons
        self.reads = 0

    def run(self):
        return run_pilot_live(signal_date=DAY, runtime=self.runtime)


@pytest.fixture
def live(monkeypatch):
    fixture = Harness(monkeypatch)
    fixture.initialize()
    return fixture


def test_single_bound_submission(live):
    receipt = live.run()
    assert receipt.status == "completed", receipt.reasons
    assert receipt.evidence and receipt.evidence.submitted == 1
    assert live.ib.qualified == 1 and live.reads == 2
    [(contract, order)] = live.ib.writes
    assert contract is live.ib.confirmed_contract
    assert type(order.totalQuantity) is int and type(order.lmtPrice) is float
    assert (contract.symbol, contract.secType, contract.currency) == ("QLD", "STK", "USD")
    assert (order.action, order.account, order.orderType, order.tif, order.totalQuantity, order.lmtPrice,
            order.outsideRth) == ("BUY", PILOT_ACCOUNT, "LMT", "DAY", 2, 50, False)
    [pending] = live.risk.read_state().pending
    assert pending.attempt_id == receipt.evidence.orders[0].attempt_id
    assert live.risk.session.read_state()["attempts"][pending.attempt_id]["certainty"] == "KNOWN_PENDING"
    assert live.run().status == "blocked"
    assert len(live.ib.writes) == 1


@pytest.mark.parametrize("fault,reason", [
    ("paused", "PILOT_STOP_ACTIVE"), ("unreachable", "PILOT_CONTROL_UNAVAILABLE"),
    ("revision", "PILOT_CONTROL_UNAVAILABLE"), ("pause_resume", "PILOT_CONTROL_UNAVAILABLE"),
    ("central", "CENTRAL_HALT:"), ("heartbeats", "BROKER_HEARTBEAT:"),
    ("stale", "PILOT_QUOTE_TIME"), ("skew", "PILOT_CLOCK_SKEW"),
    ("closed", "FUSE_SESSION_BLOCKED"), ("fuse", "FUSE_STATE_PRODUCER_INVALID"),
    ("expired_fuse", "FUSE_READBACK_STALE_FAIL_CLOSED"), ("cash", "PILOT_SETTLED_CASH"),
    ("loss", "PILOT_DAILY_LOSS_LATCHED"), ("evidence", "PILOT_LOSS_EVIDENCE_STOP"),
    ("binding", "PILOT_RECONCILIATION_REQUIRED"), ("identity", "PILOT_IDENTITY_MISMATCH"),
])
def test_final_rejection_after_qualification(live, monkeypatch, fault, reason):
    def change():
        if fault == "paused":
            live.control.update(halted=True)
        elif fault == "unreachable":
            live.timeout = True
        elif fault == "revision":
            live.control.update(revision=2)
        elif fault == "pause_resume":
            live.control.update(stop_revision=3)
        elif fault == "central":
            live.halt = None
        elif fault == "heartbeats":
            live.heartbeats.clear()
        elif fault == "stale":
            live.quote = replace(live.quote, event_time=NOW - timedelta(seconds=11))
        elif fault == "skew":
            live.ib.skew = 3
        elif fault == "fuse":
            live.fuse.update(loss_breakers_armed=False)
        elif fault == "expired_fuse":
            live.fuse.update(valid_until=NOW.isoformat())
        elif fault == "cash":
            live.ib.values["SettledCash"].value = "102"
        elif fault == "loss":
            live.ib.values["NetLiquidation"].value = "970"
            live.ib.values["RealizedPnL"].value = "-30"
        elif fault == "evidence":
            live.ib.values["TotalCashValue"].value = "990"
        elif fault == "binding":
            def refuse(*args, **kwargs):
                raise PilotCapRejected("PILOT_RECONCILIATION_REQUIRED")
            monkeypatch.setattr(PilotReservationGuard, "require_bound", refuse)
        elif fault == "identity":
            live.ib.accounts.clear()

    if fault == "closed":
        def identity():
            if live.ib.qualified:
                live.ib.now = NOW.replace(hour=21)
            return live.identity
        live.runtime = replace(live.runtime, read_identity=identity)
    live.ib.on_qualify = change
    receipt = live.run()
    assert live.ib.qualified == 1 and not live.ib.writes
    assert receipt.status == "blocked" and any(code.startswith(reason) for code in receipt.reasons), receipt.reasons
    state = live.risk.read_state()
    attempts = live.risk.session.read_state()["attempts"]
    if fault in ("central", "heartbeats"):
        assert not attempts and not state.pending
    else:
        [attempt] = attempts.values()
        assert attempt["certainty"] == "TERMINAL"
        assert attempt["observation"]["status"] == "Rejected"
        assert receipt.evidence and receipt.evidence.submitted == 0 and receipt.evidence.rejected == 1
        assert receipt.evidence.orders[0].outcome == "Rejected"
        # Stale or disputed facts cannot settle even a definitive refusal.
        assert len(state.pending) == (1 if fault in ("closed", "evidence") else 0)
    if fault == "loss":
        assert state.daily_latched_at
    if fault == "evidence":
        assert state.loss_evidence_stopped_at
        live.ib.values["TotalCashValue"].value = "1000"
        live.plan = replace(live.plan, orders=())
        assert live.run().status == "completed"
        assert not live.risk.read_state().pending


@pytest.mark.parametrize("changes,reason", [
    ({"quantity": 3}, "PILOT_ORDER_LIMIT"),
    ({"symbol": "SHY"}, "PILOT_SYMBOL_NOT_ALLOWED"),
    ({"order_type": "market"}, "ORDER_INVALID"),
    ({"limit_price": 45}, "PILOT_LIMIT_DEVIATION"),
])
def test_first_refusal_stops_remaining_orders(live, changes, reason):
    live.plan = replace(live.plan, orders=(replace(live.order, **changes), live.order))
    receipt = live.run()
    assert not live.ib.writes and not live.ib.qualified
    assert reason in receipt.reasons, receipt.reasons


def test_clock_moves_during_control_read(live):
    def delay():
        if live.reads == 2:
            live.ib.now += timedelta(seconds=4)

    live.quote = replace(live.quote, event_time=NOW - timedelta(seconds=8))
    live.on_control = delay
    assert live.run().reasons == ("PILOT_QUOTE_TIME",)
    assert not live.ib.writes and live.ib.qualified == 1


@pytest.mark.parametrize("field", [
    "read_quote", "read_heartbeats", "read_halt", "read_document", "read_flex", "plan", "read_scaling",
    "read_order_keys", "read_identity", "control_env", "now", "ib", "fuse", "baseline", "release",
])
def test_missing_component_cannot_build(live, field):
    with pytest.raises((SessionGuardRejected, ValueError, RuntimeError, AttributeError)):
        build_pilot_cycle(replace(live.runtime, **{field: None}))
    assert not live.ib.writes


def test_no_permission_or_unarmed_fuse_at_batch_start(live):
    with pytest.raises(PilotControlRejected):
        build_pilot_cycle(replace(live.runtime, control_env={}))
    live.fuse.update(loss_breakers_armed=False)
    with pytest.raises(PilotFuseRejected):
        live.run()
    live.fuse.update(loss_breakers_armed=True)
    live.control.update(halted=True)
    with pytest.raises(PilotControlRejected):
        live.run()
    assert not live.ib.writes


def test_live_and_paper_cannot_switch_by_request(live):
    for entry in (run_pilot_live, run_pilot_rehearsal):
        with pytest.raises(TypeError):
            entry(signal_date=DAY, runtime=live.runtime, **{"mode": "pilot_live"})
    with pytest.raises(ValueError, match="PILOT_PAPER_REQUIRED"):
        run_pilot_rehearsal(signal_date=DAY, runtime=live.runtime)
    for flags in ({"pilot_live_enabled": False}, {"paper_enabled": True}, {"live_enabled": True}):
        with pytest.raises(SessionGuardRejected):
            build_pilot_cycle(replace(live.runtime, guard=replace(live.runtime.guard, **flags)))
    assert not live.ib.writes


@pytest.mark.parametrize("paused", [False, True])
def test_rehearsal_builds_same_chain_with_paper_permission(monkeypatch, paused):
    paper = Harness(monkeypatch, paper=True)
    paper.initialize()
    with pytest.raises(ValueError, match="PILOT_LIVE_REQUIRED"):
        run_pilot_live(signal_date=DAY, runtime=paper.runtime)
    if paused:
        paper.ib.on_qualify = lambda: paper.control.update(stop_revision=2)
    receipt = run_pilot_rehearsal(signal_date=DAY, runtime=paper.runtime)
    assert paper.ib.qualified == 1 and paper.reads == 0
    assert receipt.status == ("blocked" if paused else "completed"), receipt.reasons
    assert len(paper.ib.writes) == (0 if paused else 1)
    if not paused:
        assert paper.ib.writes[0][1].account == ACCOUNT


def test_older_reference_trade_expires_at_latest_possible_broker_time(live):
    def delay():
        if live.reads == 2:
            live.ib.now += timedelta(seconds=2)
    live.quote = replace(live.quote, trade_time=NOW - timedelta(seconds=8.5))
    live.on_control = delay
    assert live.run().reasons == ("PILOT_QUOTE_TIME",)
    assert not live.ib.writes


def test_cumulative_loss_is_persisted_before_order_checks(live):
    live.ib.values["NetLiquidation"].value = "940"
    live.ib.values["RealizedPnL"].value = "-60"
    live.plan = replace(live.plan, orders=(replace(live.order, quantity=3),))
    assert live.run().status == "blocked"
    assert live.risk.read_state().max_loss_latched_at
    assert not live.ib.writes and not live.ib.qualified


def test_duplicate_cycle_claim_prevents_a_second_grant(live):
    live.halt = None
    assert live.run().status == "blocked"
    live.halt = _clear_marker()
    assert live.run().reasons == ("PILOT_EXECUTION_CLAIM_DENIED",)
    assert not live.ib.writes and not live.risk.session.read_state()["attempts"]


def test_pre_dispatch_binding_refusal_never_reaches_adapter(live, monkeypatch):
    def reject(*args, **kwargs):
        raise PilotCapRejected("PILOT_RECONCILIATION_REQUIRED")

    monkeypatch.setattr(PilotReservationGuard, "require_bound", reject)
    assert live.run().status == "blocked"
    assert live.ib.qualified == 1 and not live.ib.writes
    assert not live.risk.read_state().pending
    [attempt] = live.risk.session.read_state()["attempts"].values()
    assert attempt["certainty"] == "TERMINAL"


def test_uninitialized_state_is_never_created_by_a_cycle(monkeypatch):
    pilot = Harness(monkeypatch)
    assert pilot.run().status == "blocked"
    assert not pilot.ib.writes and not pilot.ib.qualified


def test_second_order_cannot_ignore_new_pause(live):
    live.plan = replace(live.plan, orders=(live.order, replace(live.order, quantity=1)))

    def pause():
        if live.reads == 3:
            live.control.update(halted=True)

    live.on_control = pause
    assert live.run().reasons == ("PILOT_STOP_ACTIVE",)
    assert len(live.ib.writes) == 1


@pytest.mark.parametrize("move", [False, True])
def test_sell_rechecks_the_reserved_ask_bound(live, move):
    from ib_insync import Position, Stock

    live.ib.positions = [Position(PILOT_ACCOUNT, Stock("QLD", "SMART", "USD"), 4, 50)]
    live.runtime = replace(live.runtime, baseline=replace(live.runtime.baseline, positions={"QLD": 4}))
    live.plan = replace(live.plan, orders=(replace(live.order, side="sell", limit_price=49.99),))
    if move:
        live.ib.on_qualify = lambda: setattr(live, "quote", replace(live.quote, bid=50., ask=50.01))
    receipt = live.run()
    if move:
        # The bound reservation no longer covers two shares at the latest ask.
        assert receipt.status == "blocked" and receipt.reasons == ("PILOT_RECONCILIATION_REQUIRED",)
        assert live.ib.qualified == 1 and not live.ib.writes
    else:
        assert receipt.status == "completed", receipt.reasons
        assert len(live.ib.writes) == 1 and live.ib.writes[0][1].action == "SELL"
        assert live.risk.read_state().pending[0].order.notional_bound == 100


def test_drawdown_stop_during_qualification(live):
    from tests.test_v2_pre_submit_guard import _no_new_risk_decision

    live.runtime = replace(live.runtime, read_scaling=lambda: (
        _no_new_risk_decision() if live.ib.qualified else _normal_decision()
    ))
    assert live.run().reasons == ("OD12_NO_NEW_RISK",)
    assert live.ib.qualified == 1 and not live.ib.writes


def test_foreign_account_owner_blocks_before_reservation(live):
    from quant_platform_kit.common.execution_state import claim_account_owner

    store = build_pilot_cycle(live.runtime).store
    claim_account_owner(store, broker="ibkr", account_id=PILOT_ACCOUNT, owner_id="other-owner")
    assert live.run().reasons == ("PILOT_EXECUTION_CLAIM_DENIED",)
    assert not live.risk.read_state().pending and not live.ib.writes


@pytest.mark.parametrize("fault", ["scaling", "empty_plan"])
def test_loss_observed_before_planning_survives_rebound(live, fault):
    from tests.test_v2_pre_submit_guard import _no_new_risk_decision

    runtime, plan = live.runtime, live.plan
    if fault == "scaling":
        live.runtime = replace(runtime, read_scaling=_no_new_risk_decision)
    else:
        live.plan = PilotPlan({}, {}, False, ("INVALID",), ())
    live.ib.values["NetLiquidation"].value = "940"
    live.ib.values["RealizedPnL"].value = "-60"
    assert live.run().status == "blocked"
    state = live.risk.read_state()
    assert state.daily_latched_at and state.max_loss_latched_at
    live.runtime, live.plan = runtime, plan
    live.ib.values["NetLiquidation"].value = "1000"
    live.ib.values["RealizedPnL"].value = "0"
    assert "MAX_LOSS_REACHED" in live.run().reasons
    assert live.risk.read_state().max_loss_latched_at == state.max_loss_latched_at
    assert not live.ib.writes and not live.risk.session.read_state()["attempts"]


def test_disputed_evidence_persists_before_scaling(live):
    from tests.test_v2_pre_submit_guard import _no_new_risk_decision

    live.runtime = replace(live.runtime, read_scaling=_no_new_risk_decision)
    live.ib.values["TotalCashValue"].value = "990"
    assert "PILOT_LOSS_EVIDENCE_STOP" in live.run().reasons
    assert live.risk.read_state().loss_evidence_stopped_at and not live.ib.writes


@pytest.mark.parametrize("weight,held,side", [("0.01", 0, "buy"), ("0.05", 0, "buy"), ("0.15", 2, "sell")])
def test_order_must_match_whole_share_target(live, weight, held, side):
    from ib_insync import Position, Stock

    if held:
        live.ib.positions = [Position(PILOT_ACCOUNT, Stock("QLD", "SMART", "USD"), held, 50)]
        live.runtime = replace(live.runtime, baseline=replace(live.runtime.baseline, positions={"QLD": held}))
    live.plan = replace(live.plan, frozen_targets={"QLD": Decimal("0.15")}, targets={"QLD": Decimal(weight)},
                        orders=(replace(live.order, side=side),))
    assert live.run().reasons == ("PILOT_TARGET_MISMATCH",)
    assert not live.ib.writes and not live.risk.read_state().pending


@pytest.mark.parametrize("held,first_side,first_weight,next_side", [
    (3, "sell", "0.05", "buy"),
    (1, "buy", "0.15", "sell"),
])
def test_unbound_reservation_cannot_reverse_next_order(live, monkeypatch, held, first_side, first_weight, next_side):
    from ib_insync import Position, Stock
    from unittest.mock import Mock

    live.ib.positions = [Position(PILOT_ACCOUNT, Stock("QLD", "SMART", "USD"), held, 50)]
    live.runtime = replace(live.runtime, baseline=replace(live.runtime.baseline, positions={"QLD": held}))
    weights = {"QLD": Decimal(first_weight)}
    live.plan = PilotPlan(weights, weights, True, (), (replace(live.order, side=first_side),))
    with monkeypatch.context() as patch:
        patch.setattr(AccountSubmissionSession, "reserve", Mock(side_effect=OSError("before grant")))
        with pytest.raises(OSError, match="before grant"):
            run_pilot_live(signal_date=DAY - timedelta(days=1), runtime=live.runtime)

    [pending] = live.risk.read_state().pending
    assert (pending.order.side, pending.order.quantity) == (first_side, 2)
    assert pending.attempt_id is None and pending.working is None
    assert not live.ib.writes and not live.risk.session.read_state()["attempts"]

    weights = {"QLD": Decimal("0.1")}
    live.plan = PilotPlan(weights, weights, True, (), (replace(live.order, side=next_side, quantity=1),))
    receipt = live.run()
    assert receipt.status == "blocked" and receipt.reasons == ("PILOT_TARGET_MISMATCH",)
    assert not live.ib.writes and not live.risk.session.read_state()["attempts"]
    assert live.risk.read_state().pending == (pending,)


@pytest.mark.parametrize("reason", ["CENTRAL_HALT:EXPIRED_MARKER", "BROKER_HEARTBEAT:STALE_SOURCE:ibkr_gateway"])
def test_final_calendar_delay_expires_health_without_reread(live, monkeypatch, reason):
    from unittest.mock import Mock

    if reason.startswith("CENTRAL"):
        live.halt["expires_at"] = (NOW + timedelta(seconds=1)).isoformat()
    else:
        live.heartbeats = _healthy_observations(NOW - timedelta(seconds=109))
    halt, heartbeats = Mock(return_value=live.halt), Mock(return_value=live.heartbeats)
    live.runtime = replace(live.runtime, read_halt=halt, read_heartbeats=heartbeats)
    reads = []

    def slow_calendar(**kwargs):
        if live.reads == 2:
            reads.append((halt.call_count, heartbeats.call_count))
            live.ib.now += timedelta(seconds=2)
        return cached_session(**kwargs)

    monkeypatch.setattr(sessions, "resolve_market_session", slow_calendar)
    assert live.run().reasons == (reason,)
    assert reads == [(halt.call_count, heartbeats.call_count)]
    assert not live.ib.writes


@pytest.mark.parametrize("fault", ["empty", "timeout", "wrong_symbol"])
def test_failed_qualification_takes_no_reservation_or_grant(live, fault):
    def fail(contract):
        if fault == "timeout":
            raise TimeoutError()
        if fault == "wrong_symbol":
            contract.symbol, contract.conId = "SHY", 1
            return [contract]
        return []

    live.ib.qualifyContracts = fail
    assert live.run().reasons == ("PILOT_CONTRACT_INVALID",)
    assert not live.risk.read_state().pending and not live.risk.session.read_state()["attempts"]
    assert not live.ib.writes


@pytest.mark.parametrize("changes", PAPER_GUARD_MISMATCHES)
def test_rehearsal_rejects_guard_mismatch(monkeypatch, changes):
    paper = Harness(monkeypatch, paper=True)
    paper.initialize()
    runtime = replace(paper.runtime, guard=replace(paper.runtime.guard, **changes))
    receipt = run_pilot_rehearsal(signal_date=DAY, runtime=runtime)
    assert receipt.status == "blocked" and not paper.ib.qualified and not paper.ib.writes


@pytest.mark.parametrize("changes", PAPER_IDENTITY_MISMATCHES)
def test_rehearsal_rejects_identity_mismatch(monkeypatch, changes):
    paper = Harness(monkeypatch, paper=True)
    paper.initialize()
    paper.identity = replace(paper.identity, **changes)
    receipt = run_pilot_rehearsal(signal_date=DAY, runtime=paper.runtime)
    assert receipt.status == "blocked" and not paper.ib.qualified and not paper.ib.writes


@pytest.mark.parametrize("missing", [True, False])
def test_rehearsal_requires_independent_resource_approval(monkeypatch, missing):
    paper = Harness(monkeypatch, paper=True)
    paper.initialize()
    approval = paper.runtime.paper_approval
    assert approval
    changed = replace(approval, namespace=replace(paper.ns, trading_switch="different-switch"))
    runtime = replace(paper.runtime, paper_approval=None if missing else changed)
    with pytest.raises(SessionGuardRejected):
        build_pilot_cycle(runtime)
    receipt = run_pilot_rehearsal(signal_date=DAY, runtime=runtime)
    assert receipt.status == "blocked" and not paper.ib.qualified and not paper.ib.writes


def test_rehearsal_build_error_has_redacted_blocked_receipt(monkeypatch):
    from unittest.mock import Mock

    paper = Harness(monkeypatch, paper=True)
    runtime = replace(paper.runtime, read_identity=Mock(side_effect=OSError(ACCOUNT)))
    receipt = run_pilot_rehearsal(signal_date=DAY, runtime=runtime)
    assert receipt.status == "blocked" and receipt.reasons == ("PILOT_FACTS_INCOMPLETE",)
    assert receipt.approval_id == LIMITS["approval_id"] and ACCOUNT not in repr(receipt)
    assert not paper.ib.writes


def test_downshifted_whole_share_floor(live):
    live.plan = replace(live.plan, targets={"QLD": Decimal("0.075")}, orders=(replace(live.order, quantity=1),))
    assert live.run().status == "completed"
    assert len(live.ib.writes) == 1 and live.ib.writes[0][1].totalQuantity == 1


def test_target_delta_changes_before_placement(live):
    live.ib.on_qualify = lambda: setattr(live, "quote", replace(live.quote, ask=50.01))
    assert live.run().reasons == ("PILOT_TARGET_MISMATCH",)
    assert not live.ib.writes


def test_limit_not_representable_by_adapter_is_rejected_before_claim(live):
    order = replace(live.order, limit_price=Decimal("49.99999999999999999"))
    live.plan = replace(live.plan, orders=(order,))
    assert live.run().reasons == ("ORDER_INVALID",)
    assert not live.risk.read_state().pending and not live.risk.session.read_state()["attempts"]
    assert not live.ib.qualified and not live.ib.writes


def _broker_book(live, quantity, price: float = 50, *, prices=None):
    from ib_insync import Position, Stock

    [item] = live.risk.read_state().pending
    live.runtime = replace(live.runtime, read_order_keys=lambda: {(21, 1, 7): item.order.order_key})
    live.plan = replace(live.plan, orders=())
    ib = live.ib
    prices = prices or [price] * quantity
    ib.executions = [fill(eid=f"fill-{i}", price=p, fee=0) for i, p in enumerate(prices)]
    for row in ib.executions:
        row.execution.acctNumber = PILOT_ACCOUNT
        row.execution.orderRef = item.attempt_id
    ib.positions = [Position(PILOT_ACCOUNT, Stock("QLD", "SMART", "USD"), quantity, price)]
    ib.values["TotalCashValue"].value = str(1000 - sum(Decimal(str(p)) for p in prices))
    ib.active = []
    total = int(item.order.quantity)
    if quantity < total:
        working = trade("BUY")
        working.order.account, working.order.totalQuantity = PILOT_ACCOUNT, total
        working.order.lmtPrice = float(item.order.limit_price)
        working.orderStatus.filled, working.orderStatus.remaining = quantity, total - quantity
        ib.active = [working]


def _unknown_submission(live, fault):
    original = live.ib.placeOrder

    def uncertain(*args):
        placed = original(*args)
        if fault in ("incomplete", "permanent", "ack-different", "fill-0"):
            placed.orderStatus.status = "Filled"
            if fault == "permanent":
                placed.order.permId = 22
            if fault in ("ack-different", "fill-0"):
                placed.orderStatus.filled = 1
                placed.orderStatus.avgFillPrice = 50
                placed.fills = [SimpleNamespace(execution=SimpleNamespace(execId=fault))]
            return placed
        if fault == "guard_after_place":
            raise SessionGuardRejected("late")
        raise TimeoutError() if fault == "timeout" else ConnectionError()

    live.ib.placeOrder = uncertain
    receipt = run_pilot_live(signal_date=DAY - timedelta(days=1), runtime=live.runtime)
    assert receipt.status == "unknown" and receipt.reasons == ("PILOT_RECONCILIATION_REQUIRED",)
    assert receipt.evidence and receipt.evidence.submitted == receipt.evidence.unresolved == 1
    [item] = live.risk.read_state().pending
    assert live.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "UNKNOWN"
    assert live.ib.writes[0][1].orderRef == item.attempt_id
    return item


@pytest.mark.parametrize("fault", ["timeout", "disconnect", "incomplete", "guard_after_place"])
def test_unknown_never_replayed_or_released_even_with_fill(live, fault):
    item = _unknown_submission(live, fault)
    assert live.run().status == "blocked"
    plan = live.plan
    _broker_book(live, 2)
    live.plan = plan
    assert live.run().status == "blocked"
    state = live.risk.read_state()
    assert state.review_required and state.pending == (item,) and state.filled_turnover_usd == 100
    assert not state.fills
    assert {f.execution_id for f in state.provisional_fills} == {"fill-0", "fill-1"}
    assert all(f.order_key == item.order.order_key for f in state.provisional_fills)
    assert live.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "UNKNOWN"
    assert len(live.ib.writes) == live.ib.qualified == 1


def _terminal_book(live, item, quantity=2):
    from ib_insync import LimitOrder, OrderStatus, Stock, Trade

    _broker_book(live, quantity)
    live.ib.active = []
    status = "Filled" if quantity == 2 else "Cancelled"
    # Completed orders carry the broker's reference and quantity, but the SDK
    # leaves the average price on the separate orderStatus callback.
    order = LimitOrder("BUY", 2, 50, account=PILOT_ACCOUNT, permId=21, orderRef=item.attempt_id,
                       filledQuantity=quantity, tif="DAY")
    completed = Trade(Stock("QLD", "SMART", "USD"), order, OrderStatus(status=status))
    callback = OrderStatus(orderId=7, clientId=1, permId=21, status=status, filled=quantity,
                           remaining=2 - quantity, avgFillPrice=50 if quantity else 0)
    live.ib.reqCompletedOrders = lambda apiOnly: [completed]
    contract, submitted = live.ib.writes[0]
    live.ib.trades = lambda: [Trade(contract, submitted, callback)]
    return completed, callback


@pytest.mark.parametrize("fault,quantity", [("timeout", 2), ("incomplete", 2), ("disconnect", 1), ("timeout", 0)])
def test_unknown_settles_only_against_independent_terminal(live, fault, quantity):
    item = _unknown_submission(live, fault)
    _broker_book(live, quantity)
    assert live.run().status == "blocked"
    provisional = live.risk.read_state().provisional_fills
    assert len(provisional) == quantity
    _terminal_book(live, item, quantity)
    for _ in range(2):
        receipt = live.run()
        assert receipt.status == "completed", receipt.reasons
        state = live.risk.read_state()
        assert not state.pending and not state.review_required and not state.provisional_fills
        assert state.fills == provisional and state.filled_turnover_usd == 50 * quantity
    [attempt] = live.risk.session.read_state()["attempts"].values()
    assert attempt["certainty"] == "TERMINAL" and attempt["filled_quantity"] == quantity
    assert attempt["pilot_resolution"]["broker_order_id"] == "1:7"
    assert len(live.ib.writes) == live.ib.qualified == 1


@pytest.mark.parametrize("conflict", [
    "reference", "account", "permanent_id", "client", "duplicate", "status", "quantity",
    "no_average", "amount", "execution_id", "read_error", "ambiguous_key", "remaining",
])
def test_unknown_terminal_conflict_retains_reservation(live, conflict):
    item = _unknown_submission(live, "timeout")
    _broker_book(live, 2)
    assert live.run().status == "blocked"
    completed, callback = _terminal_book(live, item)
    if conflict == "reference":
        completed.order.orderRef = ""
    elif conflict == "account":
        completed.order.account = "other"
    elif conflict == "permanent_id":
        completed.order.permId += 1
    elif conflict == "client":
        callback.clientId += 1
    elif conflict == "ambiguous_key":
        live.runtime = replace(live.runtime, read_order_keys=lambda: {
            (21, 1, 7): item.order.order_key, (22, 1, 8): item.order.order_key,
        })
    elif conflict == "remaining":
        callback.remaining = 1
    elif conflict == "duplicate":
        live.ib.reqCompletedOrders = lambda apiOnly: [completed, completed]
    elif conflict == "status":
        completed.orderStatus.status = "Submitted"
    elif conflict == "quantity":
        completed.order.filledQuantity = 1
    elif conflict == "no_average":
        live.ib.trades = lambda: [completed]
    elif conflict == "amount":
        callback.avgFillPrice = 49
    elif conflict == "execution_id":
        live.ib.executions[0].execution.execId = "changed"
        live.ib.executions[0].commissionReport.execId = "changed"
    else:
        def unavailable(apiOnly):
            raise TimeoutError()
        live.ib.reqCompletedOrders = unavailable
    receipt = live.run()
    assert receipt.status == "blocked" and "PILOT_RECONCILIATION_REQUIRED" in receipt.reasons
    state = live.risk.read_state()
    assert state.review_required and state.pending == (item,) and not state.fills
    assert len(state.provisional_fills) == 2 and state.filled_turnover_usd == 100
    assert live.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "UNKNOWN"
    assert not live.ib.RaiseRequestErrors and len(live.ib.writes) == 1


def _assert_unknown_blocks_new_signal(live, item, filled):
    weights = {"QLD": Decimal("0.2" if filled else "0.1")}
    live.plan = PilotPlan(weights, weights, True, (), (live.order,))
    # The first claim was for yesterday. A new date would otherwise allow a new buy.
    qualified = live.ib.qualified
    receipt = live.run()
    assert receipt.status == "blocked" and "PILOT_RECONCILIATION_REQUIRED" in receipt.reasons
    state = live.risk.read_state()
    assert state.review_required and state.pending == (item,) and not state.fills
    assert live.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "UNKNOWN"
    assert len(live.ib.writes) == 1 and live.ib.qualified == qualified


@pytest.mark.parametrize("conflict", ["fill_ref", "permanent", "submitted", "extra_callback", "callback_ref"])
def test_unknown_conflicting_identity_blocks_new_signal(live, conflict):
    from ib_insync import Trade

    item = _unknown_submission(live, "permanent" if conflict == "permanent" else "timeout")
    quantity = 0 if conflict in ("submitted", "extra_callback") else 2
    _, callback = _terminal_book(live, item, quantity)
    if conflict == "fill_ref":
        live.ib.executions[0].execution.orderRef = "other"
    elif conflict == "permanent":
        # Only the persisted receipt retains the original permId after a restart.
        live.ib.writes[0][1].permId = 21
    elif conflict == "submitted":
        callback.permId, callback.status = 22, "Submitted"
    elif conflict == "extra_callback":
        contract, order = live.ib.writes[0]
        extra = replace(callback, permId=22, status="Submitted")
        live.ib.trades = lambda: [Trade(contract, order, callback), Trade(contract, order, extra)]
    elif conflict == "callback_ref":
        live.ib.writes[0][1].orderRef = "other"
    live.runtime = replace(live.runtime, _working={})
    _assert_unknown_blocks_new_signal(live, item, quantity)


def test_unknown_does_not_offer_resolution_with_conflicting_open_order(live, monkeypatch):
    item = _unknown_submission(live, "timeout")
    _terminal_book(live, item, 0)
    working = trade("BUY")
    working.order.account, working.order.orderRef = PILOT_ACCOUNT, item.attempt_id
    working.order.permId, working.order.orderId = 22, 8
    working.order.totalQuantity, working.orderStatus.filled = 2, 0
    live.ib.cached = [working]
    live.runtime = replace(live.runtime, read_order_keys=lambda: {
        (21, 1, 7): item.order.order_key, (22, 1, 8): "other",
    })
    resolutions = []
    observe = PilotReservationGuard.observe_pilot_risk

    def capture(guard, *, facts, resolution=None):
        resolutions.append(resolution)
        return observe(guard, facts=facts, resolution=resolution)

    monkeypatch.setattr(PilotReservationGuard, "observe_pilot_risk", capture)
    _assert_unknown_blocks_new_signal(live, item, 0)
    assert resolutions == [None]


def test_missing_first_receipt_cannot_be_treated_as_empty(live, monkeypatch):
    create = live.objects.create_text

    def fail_ack(key, value, content_type):
        if key.endswith("/pilot_ack.json"):
            raise OSError("unavailable")
        return create(key, value, content_type)

    monkeypatch.setattr(live.objects, "create_text", fail_ack)
    item = _unknown_submission(live, "ack-different")
    _terminal_book(live, item)
    _assert_unknown_blocks_new_signal(live, item, 2)


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("ack", ["ack-different", "fill-0"])
def test_unknown_first_receipt_execution_ids_survive_restart(live, restart, ack):
    item = _unknown_submission(live, ack)
    if restart:
        writes = live.ib.writes
        live.ib = TradingIB(PILOT_ACCOUNT)
        live.ib.writes = writes
        live.runtime = replace(live.runtime, ib=live.ib, _working={})
    _terminal_book(live, item)
    if ack == "fill-0":
        assert live.run().status == "completed"
        assert not live.risk.read_state().pending
    else:
        _assert_unknown_blocks_new_signal(live, item, 2)
        assert {f.execution_id for f in live.risk.read_state().provisional_fills} == {"fill-0", "fill-1"}


def test_unknown_acknowledged_execution_on_another_order_is_not_coverage(live):
    from ib_insync import Position, Stock

    item = _unknown_submission(live, "ack-different")
    _terminal_book(live, item)
    other = fill("ack-different", fee=0)
    other.execution.acctNumber = PILOT_ACCOUNT
    other.execution.orderRef = "other"
    other.execution.permId, other.execution.orderId = 22, 8
    live.ib.executions.append(other)
    live.ib.positions = [Position(PILOT_ACCOUNT, Stock("QLD", "SMART", "USD"), 3, 50)]
    live.ib.values["TotalCashValue"].value = "850"
    live.runtime = replace(live.runtime, read_order_keys=lambda: {
        (21, 1, 7): item.order.order_key, (22, 1, 8): "other",
    }, _working={})
    assert live.run().status == "blocked"
    assert live.risk.read_state().pending == (item,)
    assert live.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "UNKNOWN"


@pytest.mark.parametrize("conflict,restart", [
    (None, False), (None, True), ("permanent", False), ("permanent", True),
    ("fill_ref", False), ("client", False), ("missing_ack", True), ("ack-different", True),
])
def test_terminal_receipt_requires_matching_execution_identity(live, conflict, restart):
    original = live.ib.placeOrder

    def filled(*args):
        placed = original(*args)
        placed.order.permId = 22 if conflict == "permanent" else 21
        placed.orderStatus = SimpleNamespace(status="Filled", filled=2, avgFillPrice=50)
        ids = ["ack-different"] if conflict == "ack-different" else ["fill-0", "fill-1"]
        placed.fills = [fill(eid, fee=0) for eid in ids]
        for row in placed.fills:
            row.execution.acctNumber = PILOT_ACCOUNT
            row.execution.permId = placed.order.permId
            row.execution.orderRef = placed.order.orderRef
        if conflict == "client":
            placed.fills[0].execution.clientId = 2
        return placed

    live.ib.placeOrder = filled
    assert live.run().status == "completed"
    [item] = live.risk.read_state().pending
    assert live.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "TERMINAL"
    if restart:
        live.ib = TradingIB(PILOT_ACCOUNT)
        live.runtime = replace(live.runtime, ib=live.ib, _working={})
    _broker_book(live, 2)
    if conflict == "fill_ref":
        live.ib.executions[0].execution.orderRef = "other"
    if conflict == "missing_ack":
        del live.objects[next(key for key in live.objects if key.endswith("/pilot_ack.json"))]
    receipt = live.run()
    state = live.risk.read_state()
    if conflict:
        assert receipt.status == "blocked" and "PILOT_RECONCILIATION_REQUIRED" in receipt.reasons
        assert state.review_required and state.pending == (item,)
    else:
        assert receipt.status == "completed" and not state.review_required and not state.pending
        assert {f.execution_id for f in state.fills} == {"fill-0", "fill-1"}


def test_ack_working_partial_then_filled(live):
    assert live.run().status == "completed"
    for count in (0, 1, 1, 2):
        _broker_book(live, count)
        receipt = live.run()
        assert receipt.status == "completed", receipt.reasons
        assert receipt.evidence and receipt.evidence.reconciliation.fills == "matched"
        state = live.risk.read_state()
        assert not state.review_required and state.filled_turnover_usd == 50 * count
        if count < 2:
            [item] = state.pending
            assert item.working and item.working.quantity == 2 - count
        else:
            assert not state.pending
    [attempt] = live.risk.session.read_state()["attempts"].values()
    assert attempt["certainty"] == "TERMINAL" and attempt["filled_quantity"] == 2
    assert len(live.ib.writes) == 1


def _partial_ack(live, initial_ack):
    original = live.ib.placeOrder

    def partial(*args):
        placed = original(*args)
        placed.orderStatus = SimpleNamespace(status="PartiallyFilled", filled=1, avgFillPrice=49.9)
        placed.fills = [SimpleNamespace(execution=SimpleNamespace(execId=initial_ack))]
        return placed

    live.ib.placeOrder = partial


@pytest.mark.parametrize("initial_ack", ["missing", "fill-0"])
def test_first_snapshot_matches_partial_ack_before_settlement(live, initial_ack):
    _partial_ack(live, initial_ack)
    assert live.run().status == "completed"
    [item] = live.risk.read_state().pending
    for prices in ([49.9], [49.9, 50]):
        _broker_book(live, len(prices), prices=prices)
        receipt = live.run()
        state = live.risk.read_state()
        attempt = live.risk.session.read_state()["attempts"][item.attempt_id]
        if initial_ack == "missing":
            assert receipt.status == "blocked" and "PILOT_RECONCILIATION_REQUIRED" in receipt.reasons
            assert state.review_required and state.pending == (item,)
            assert attempt["certainty"] == "KNOWN_PENDING" and attempt["filled_quantity"] == 1
        else:
            assert receipt.status == "completed" and not state.review_required
            assert bool(state.pending) == (len(prices) == 1)
            assert attempt["certainty"] == ("KNOWN_PENDING" if state.pending else "TERMINAL")
            assert attempt["filled_quantity"] == len(prices)
    assert len(live.ib.writes) == 1


@pytest.mark.parametrize("initial_ack", [None, "fill-0", "missing"])
def test_reordered_duplicate_fills_match_prior_execution_ids(live, initial_ack):
    if initial_ack:
        _partial_ack(live, initial_ack)
    assert live.run().status == "completed"
    if not initial_ack:
        _broker_book(live, 1, 49.9)
        assert live.run().status == "completed"
        assert live.risk.read_state().filled_turnover_usd == Decimal("49.90")
    _broker_book(live, 2, prices=[49.9, 50])
    first, second = live.ib.executions
    for rows in ([second, first, second], [first, second, first]):
        live.ib.executions = rows
        receipt = live.run()
        state = live.risk.read_state()
        if initial_ack == "missing":
            assert receipt.status == "blocked" and state.review_required and state.pending
            [attempt] = live.risk.session.read_state()["attempts"].values()
            assert attempt["certainty"] == "KNOWN_PENDING" and attempt["filled_quantity"] == 1
            break
        assert receipt.status == "completed", receipt.reasons
        assert not state.review_required and not state.pending
        assert len(state.fills) == 2 and state.filled_turnover_usd == Decimal("99.90")
    assert len(live.ib.writes) == 1


def test_repriced_prior_execution_cannot_be_replaced_by_new_fill(live):
    assert live.run().status == "completed"
    _broker_book(live, 1, 49.9)
    assert live.run().status == "completed"
    _broker_book(live, 2, prices=[50, 49.9])
    live.ib.executions.reverse()
    assert live.run().status == "blocked"
    [attempt] = live.risk.session.read_state()["attempts"].values()
    assert attempt["certainty"] == "KNOWN_PENDING" and attempt["filled_quantity"] == 1
    assert live.risk.read_state().review_required


def test_repeating_average_keeps_exact_fill_total(live):
    live.quote = replace(live.quote, bid=29.99, ask=30., trade_price=30.)
    live.plan = replace(live.plan, orders=(replace(live.order, quantity=3, limit_price=30),))
    assert live.run().status == "completed"
    _broker_book(live, 3, 30, prices=[29.99, 30, 30])
    for _ in range(2):
        receipt = live.run()
        assert receipt.status == "completed", receipt.reasons
        state = live.risk.read_state()
        assert state.filled_turnover_usd == Decimal("89.99") and not state.review_required and not state.pending


def test_repeating_partial_average_survives_replay_then_new_fill(live):
    live.quote = replace(live.quote, bid=24.99, ask=25., trade_price=25.)
    live.plan = replace(live.plan, orders=(replace(live.order, quantity=4, limit_price=25),))
    assert live.run().status == "completed"
    for count in (3, 3, 4):
        _broker_book(live, count, 25, prices=[24.99] + [25] * (count - 1))
        live.ib.executions.reverse()
        receipt = live.run()
        assert receipt.status == "completed", receipt.reasons
        state = live.risk.read_state()
        assert state.filled_turnover_usd == 25 * count - Decimal("0.01")
        assert bool(state.pending) == (count < 4) and not state.review_required


@pytest.mark.parametrize("price", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("filled", [0, 2])
def test_nonfinite_average_is_missing(live, price, filled):
    original = live.ib.placeOrder

    def acknowledge(*args):
        placed = original(*args)
        placed.orderStatus = SimpleNamespace(status="Filled" if filled else "Submitted",
                                             filled=filled, avgFillPrice=price)
        return placed

    live.ib.placeOrder = acknowledge
    receipt = live.run()
    [attempt] = live.risk.session.read_state()["attempts"].values()
    assert attempt["observation"]["average_fill_price"] is None
    assert attempt["filled_quantity"] == filled
    assert receipt.status == ("unknown" if filled else "completed")
    assert attempt["certainty"] == ("UNKNOWN" if filled else "KNOWN_PENDING")
    assert len(live.ib.writes) == 1 and live.risk.read_state().pending


@pytest.mark.parametrize("reported,actual", [(50, 49), (49, 50), (50, 50)])
def test_terminal_requires_matching_gross_fills(live, reported, actual):
    original = live.ib.placeOrder

    def filled(*args):
        placed = original(*args)
        placed.orderStatus = SimpleNamespace(status="Filled", filled=2, avgFillPrice=reported)
        return placed

    live.ib.placeOrder = filled
    assert live.run().status == "completed"
    _broker_book(live, 2, actual)
    receipt = live.run()
    state = live.risk.read_state()
    assert len(live.ib.writes) == 1 and state.filled_turnover_usd == 2 * max(reported, actual)
    if reported != actual:
        assert receipt.status == "blocked" and "PILOT_RECONCILIATION_REQUIRED" in receipt.reasons
        assert state.review_required and len(state.pending) == 1
    else:
        assert receipt.status == "completed" and not state.review_required and not state.pending


@pytest.mark.parametrize("fault", ["none", "prepared", "working"])
def test_orphan_recovery_requires_no_grant_and_no_broker_order(live, monkeypatch, fault):
    from unittest.mock import Mock

    with monkeypatch.context() as patch:
        if fault == "prepared":
            patch.setattr(PilotReservationGuard, "bind_submission", Mock(side_effect=OSError("after grant")))
        else:
            patch.setattr(AccountSubmissionSession, "reserve", Mock(side_effect=OSError("before grant")))
        with pytest.raises(OSError):
            run_pilot_live(signal_date=DAY - timedelta(days=1), runtime=live.runtime)
    [item] = live.risk.read_state().pending
    assert not item.attempt_id and not live.ib.writes
    live.ib.now += timedelta(seconds=1)
    if fault == "working":
        _broker_book(live, 0)
    receipt = live.run()
    if fault == "none":
        assert receipt.status == "completed", receipt.reasons
        [new] = live.risk.read_state().pending
        assert new.attempt_id and new.reservation_id != item.reservation_id and len(live.ib.writes) == 1
    else:
        assert receipt.status == "blocked" and not live.ib.writes
        assert live.risk.read_state().pending == (item,)


@pytest.mark.parametrize("point", ["post_cap", "final_bound"])
def test_refusal_inside_dispatch_is_terminal(live, monkeypatch, point):
    original = PilotReservationGuard.require_bound
    calls = 0

    def require_bound(self, **kwargs):
        nonlocal calls
        calls += 1
        original(self, **kwargs)
        if point == "post_cap":
            live.halt = None
        elif calls == 2:
            raise PilotCapRejected("STATE_CONFLICT")

    monkeypatch.setattr(PilotReservationGuard, "require_bound", require_bound)
    receipt = live.run()
    assert receipt.status == "blocked" and not live.ib.writes
    assert receipt.evidence and receipt.evidence.rejected == 1 and receipt.evidence.unresolved == 0
    [attempt] = live.risk.session.read_state()["attempts"].values()
    assert attempt["certainty"] == "TERMINAL"
    assert attempt["observation"]["broker_order_id"] is None
    if point == "post_cap":
        assert calls == 1 and receipt.reasons[0].startswith("CENTRAL_HALT:")
    else:
        assert calls == 2 and receipt.reasons == ("STATE_CONFLICT",)
        assert any("not_submitted" in key and "STATE_CONFLICT" in value for key, value in live.objects.items())


@pytest.mark.parametrize("rejected", [True, False])
def test_unreadable_cap_preserves_failure_receipt(live, monkeypatch, rejected):
    original = PilotReservationGuard.require_bound
    place = live.ib.placeOrder
    calls = 0

    def unavailable(self):
        raise OSError("storage unavailable")

    def require_bound(self, **kwargs):
        nonlocal calls
        calls += 1
        original(self, **kwargs)
        if calls == 2 and rejected:
            monkeypatch.setattr(GcsPilotCapStateStore, "load", unavailable)
            raise PilotCapRejected("STATE_CONFLICT")

    def timeout(*args):
        place(*args)
        monkeypatch.setattr(GcsPilotCapStateStore, "load", unavailable)
        raise TimeoutError()

    monkeypatch.setattr(PilotReservationGuard, "require_bound", require_bound)
    live.ib.placeOrder = timeout
    receipt = live.run()
    assert receipt.status == ("blocked" if rejected else "unknown")
    assert receipt.reasons[0] == ("STATE_CONFLICT" if rejected else "PILOT_RECONCILIATION_REQUIRED")
    assert "STATE_UNAVAILABLE" in receipt.reasons and receipt.evidence is None
    assert len(live.ib.writes) == (0 if rejected else 1)
    [attempt] = live.risk.session.read_state()["attempts"].values()
    assert attempt["certainty"] == ("TERMINAL" if rejected else "UNKNOWN")
    if rejected:
        assert any("not_submitted" in key and "STATE_CONFLICT" in value for key, value in live.objects.items())


@pytest.mark.parametrize("fault", ["wrong_id", "missing_owner", "missing_remaining", "missing_snapshot"])
def test_incomplete_reconciliation_stops_and_retains(live, fault):
    assert live.run().status == "completed"
    [item] = live.risk.read_state().pending
    _broker_book(live, 1)
    if fault == "wrong_id":
        live.runtime = replace(live.runtime, read_order_keys=lambda: {(21, 1, 8): item.order.order_key})
        live.ib.active[0].order.orderId = live.ib.executions[0].execution.orderId = 8
    elif fault == "missing_owner":
        live.runtime = replace(live.runtime, _working={})
    elif fault == "missing_remaining":
        live.ib.active = []
    else:
        live.ib.reqAllOpenOrders = lambda: None
    receipt = live.run()
    assert receipt.status == "blocked" and "PILOT_RECONCILIATION_REQUIRED" in receipt.reasons
    assert live.risk.read_state().pending == (item,) and len(live.ib.writes) == 1
    assert live.risk.session.read_state()["attempts"][item.attempt_id]["certainty"] == "KNOWN_PENDING"
