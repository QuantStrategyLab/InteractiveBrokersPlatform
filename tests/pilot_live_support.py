"""Shared synthetic harness for pilot live and rehearsal tests."""

import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from functools import cache
from importlib.metadata import version
from io import BytesIO
from threading import RLock
from types import SimpleNamespace

from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common import session_guarded_execution_port as sessions
from quant_platform_kit.common._account_run_lease import lease_uri
from quant_platform_kit.common._execution_state_writer_identity import DeploymentWriterIdentity, initialize_writer_ownership
from quant_platform_kit.common.execution_state import (
    AccountSubmissionSession,
    ExecutionMarkerStore,
)
from quant_platform_kit.common.models import OrderIntent
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard
from quant_platform_kit.common.runtime_control_client import (
    PilotControlPermit,
)
from quant_platform_kit.risk import FlowAdjustedHwmState, load_v2_policy
from quant_platform_kit.risk.capital_scaling import advance_capital_scaling
from quant_platform_kit.risk.fuse_readback_store import (
    PilotFuseSource,
)

from interactive_brokers_platform.application.v2_pilot_baseline import BaselineState
from interactive_brokers_platform.application.v2_pilot_coverage import TradeConfirmations
from interactive_brokers_platform.application.v2_pilot_facts import _ET
from interactive_brokers_platform.application.v2_pilot_live_factory import (
    PilotPlan,
    PilotRuntime,
    build_pilot_cycle,
)
from interactive_brokers_platform.application.v2_pilot_market import BrokerQuote
from interactive_brokers_platform.application.v2_pilot_plan import PilotScalingState
from interactive_brokers_platform.application.v2_pilot_signal_state import SignalState
from interactive_brokers_platform.application.v2_pilot_rehearsal import (
    PaperApproval,
    PaperIdentity,
    PilotNamespace,
)
from interactive_brokers_platform.application.v2_pre_submit_guard import (
    V2PreSubmitGuardConfig,
)
from interactive_brokers_platform.entrypoints.v2_pilot_live import run_pilot_live
from tests.test_v2_pilot_config import ACCOUNT, BINDING, CAP, LIMITS, NOW
from tests.test_v2_pilot_facts import DAY, PRIOR, FakeIB, report
from tests.test_v2_pre_submit_guard import (
    PILOT_ACCOUNT,
    PILOT_STATE_URI,
    _clear_marker,
    _FakeGcsBlob,
    _FakeGcsClient,
    _healthy_observations,
    _normal_decision,
)

cached_session = cache(sessions.resolve_market_session)


class Objects(dict):
    def __init__(self):
        super().__init__()
        self.lock = RLock()
        self.versions = {}

    def read_text_versioned(self, key):
        with self.lock:
            return self[key], str(self.versions[key])

    def write_text_if_version(self, key, value, version, content_type):
        with self.lock:
            if key not in self or str(self.versions[key]) != version:
                return False
            self[key] = value
            self.versions[key] += 1
            return True

    def list(self, prefix):
        return [key for key in self if key.startswith(prefix)]

    def exists(self, key):
        return key in self

    def read_text(self, key):
        return self[key]

    def create_text(self, key, value, content_type):
        with self.lock:
            if key in self:
                return False
            self[key] = value
            self.versions[key] = self.versions.get(key, 0) + 1
            return True


def age_after_reservation(monkeypatch, pilot, seconds):
    """Enter reservation at half age, then let the same book age before the final snapshot."""
    pilot.quote = replace(pilot.quote, event_time=pilot.ib.now - timedelta(seconds=5))
    reserve = PilotReservationGuard.reserve_order

    def slow(guard, order, *, facts):
        item = reserve(guard, order, facts=facts)
        pilot.ib.now += timedelta(seconds=seconds - 5)
        return item

    monkeypatch.setattr(PilotReservationGuard, "reserve_order", slow)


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
        self.cancels = []
        self.on_qualify = lambda: None

    def reqExecutions(self, request):
        assert request.acctCode == self.accounts[0]
        since = datetime.strptime(request.time, "%Y%m%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)
        midnight = datetime.combine(self.now.astimezone(_ET).date(), time.min, _ET)
        return [row for row in self.executions if row.execution.time >= max(since, midnight)]

    def confirmations(self, start, end):
        # Flex has independent access to the history before the first Gateway query.
        midnight = datetime.combine(self.now.astimezone(_ET).date(), time.min, _ET)
        rows = tuple(row for row in self.executions if start <= row.execution.time < end)
        return TradeConfirmations(self.accounts[0], start, midnight, rows)

    def reqCurrentTime(self):
        return self.now + timedelta(seconds=self.skew)

    def qualifyContracts(self, contract):
        self.qualified += 1
        self.confirmed_contract = contract
        self.on_qualify()
        return [contract]

    def placeOrder(self, contract, order):
        self.writes.append((contract, order))
        order.clientId = self.client.clientId
        order.orderId = 7
        return SimpleNamespace(order=order, orderStatus=SimpleNamespace(status="Submitted", filled=0))

    def cancelOrder(self, order):
        self.cancels.append(order)
        return next(t for t in self.active if t.order is order)

    def reqCompletedOrders(self, apiOnly):
        assert not apiOnly and self.RaiseRequestErrors
        return []

    def trades(self):
        return []


def initial_signal(day=DAY, nav=1000.0, regime=True, *, peak_index=1.0):
    spec = load_v2_policy()
    assert spec.lambda_curve is not None
    tier = LIMITS["risk_tier"]
    d = advance_capital_scaling(
        None, config=spec.capital_scaling_config(tier), curve=spec.lambda_curve, nav_s=nav,
        twr_index=1.0, rebalance=True, initial_peak_index=peak_index, initial_peak_nav_s=nav,
    )
    scaling = PilotScalingState(d.state, d.action, d.nav_s, d.dd_eff_current, d.drawdown, d.within_budget)
    hwm = FlowAdjustedHwmState(nav, nav * peak_index, twr_peak_index=peak_index, bankroll_twr_peak_index=peak_index)
    return SignalState(day, tier, hwm, scaling, regime, regime, None, {})


class Harness:
    def __init__(self, monkeypatch, *, paper=False, streaming=False, smoke_complete=False):
        if smoke_complete:
            # Ordinary-order tests start after the account's verified smoke fill.
            from interactive_brokers_platform.application import v2_pilot_live_factory

            monkeypatch.setattr(v2_pilot_live_factory, "smoke_pending", lambda session: False)
        self.objects = Objects()
        if not streaming:
            monkeypatch.setattr(
                PilotRuntime, "open_quotes",
                lambda runtime, limits, live=None: nullcontext(lambda symbol: replace(self.quote, symbol=symbol)),
            )
        monkeypatch.setattr(sessions, "resolve_market_session", cached_session)
        monkeypatch.setattr("interactive_brokers_platform.application.v2_pilot_market.resolve_market_session",
                            cached_session)
        self._mock_storage(monkeypatch)
        monkeypatch.setattr("urllib.request.build_opener", lambda *_: self)
        mode, account = ("paper", ACCOUNT) if paper else ("live", PILOT_ACCOUNT)
        self.ib = ib = TradingIB(account)
        self.ns = ns = PilotNamespace(mode, account, mode + "-switch", "gs://example-synthetic-test/" + mode,
                                     PILOT_STATE_URI, mode + "-stop", PILOT_STATE_URI + ".baseline",
                                     PILOT_STATE_URI + ".signals")
        self.target = "ibkr/synthetic"
        self.tier = LIMITS["risk_tier"]
        self.identity = PaperIdentity(ns, BINDING.account_key, self.target, mode, mode, not paper, not paper, ib)
        self._configure(paper, mode, account, ns, ib)

    def _mock_storage(self, monkeypatch):
        download = _FakeGcsBlob.download_as_text

        def media(blob, **kwargs):
            text = download(blob, **kwargs)
            blob.generation = blob._bucket.generations[blob._name]
            return text

        monkeypatch.setattr(_FakeGcsBlob, "download_as_text", media)
        client = _FakeGcsClient()
        monkeypatch.setattr(ExecutionMarkerStore, "_object_store", lambda _: self.objects)
        monkeypatch.setattr(GcsPilotCapStateStore, "_get_client", lambda _: client)

    def _configure(self, paper, mode, account, ns, ib):
        calendar = version("pandas_market_calendars")
        fuse_uri = "gs://example-synthetic-test/" + mode + "/fuse"
        limits = LIMITS | dict(target_id=self.target, calendar_version=calendar, fuse_source=fuse_uri)
        if "lower_limits" in limits:
            limits["lower_limits"] = limits["lower_limits"] | dict(
                target_id=self.target, calendar_version=calendar, fuse_source=fuse_uri)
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
        writer = DeploymentWriterIdentity(mode + "-writer", "pilot-" + mode, "gen-1")
        store = ExecutionMarkerStore(local_dir=None, cloud_prefix_uri=ns.execution_marker)
        setup = AccountSubmissionSession(
            store, broker="ibkr", account_id=account, owner_id=BINDING.strategy_id, profile=BINDING.strategy_id,
            intent_id="a" * 64, release_id="b" * 64, writer_identity=writer,
        )
        initialize_writer_ownership(setup)
        self.runtime = PilotRuntime(
            writer_identity=writer, lease_state=lease_uri(store, setup.account_root),
            guard=V2PreSubmitGuardConfig("paper" if paper else "pilot_live", "pilot-" + mode, account,
                                         pilot_live_enabled=not paper, paper_enabled=paper),
            namespace=ns, binding=BINDING, accounts_by_key={BINDING.account_key: account},
            target_id=self.target, approval_id=LIMITS["approval_id"], risk_tier=self.tier,
            release=dict(attestation_state="self_attested", release_id="test", strategy_release={"version": "test"}),
            read_document=self.docs.__getitem__, ib=ib, read_identity=lambda: replace(self.identity, broker=self.ib),
            registration_sha256="c" * 64,
            read_flex=lambda: replace(flex, content=flex.content.replace(ACCOUNT.encode(), account.encode())),
            read_trade_confirmations=ib.confirmations, read_order_keys=dict, quote_source="feed", read_halt=lambda: self.halt,
            read_heartbeats=lambda: self.heartbeats, build_scaling_reader=lambda: _normal_decision, plan=lambda *_: self.plan,
            fuse=PilotFuseSource(fuse_uri, lambda *_: json.dumps(self.fuse).encode(), "test-spec",
                                 calendar, "test-producer", "regular", 120),
            max_observation_gap=timedelta(minutes=2), now=lambda: sessions.datetime.fromisoformat(ib.now.isoformat()), monotonic=lambda: ib.now.timestamp(),
            control_env=None if paper else {
                "RUNTIME_CONTROL_CONFIG_ENDPOINT": "https://control.invalid/api/internal/runtime-control-config",
                "RUNTIME_CONTROL_CONFIG_READ_TOKEN": "<test>", "RUNTIME_CONTROL_ACCOUNT_KEY": BINDING.account_key,
            },
            paper_permit=self.paper_permit if paper else None,
            live_permit=None if paper else self.live_permit,
            live_namespace=PilotNamespace("other", "other-account", "other-switch", "other-marker",
                                          "other-cap", "other-stop", "other-baseline", "other-signals") if paper else None,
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

    def live_permit(self):
        return PilotControlPermit("ibkr", BINDING.account_key, self.target, BINDING.strategy_id,
                                  self.tier, 10, 1, 1, self.ib.now, NOW)

    def paper_permit(self):
        return PilotControlPermit("ibkr", BINDING.account_key, self.target, BINDING.strategy_id,
                                  self.tier, 1, 1, int(self.control["stop_revision"]), self.ib.now, NOW)

    def seed_baseline(self, **changes):
        b = replace(PRIOR, account_id=self.ns.account_id, **changes)
        store = GcsPilotCapStateStore(self.ns.baseline_state)
        assert store.compare_and_set(BaselineState(b, "c" * 64, self.runtime.max_observation_gap).dump(), store.load()[1])

    def initialize(self):
        self.seed_baseline()
        signals = GcsPilotCapStateStore(self.ns.signal_state)
        assert signals.compare_and_set(initial_signal().dump("c" * 64), 0)
        cycle = build_pilot_cycle(self.runtime)
        session = AccountSubmissionSession(
            cycle.store, broker="ibkr", account_id=self.ns.account_id, owner_id=BINDING.strategy_id,
            profile=BINDING.strategy_id, intent_id="a" * 64, release_id=cycle.release_id, writer_identity=self.runtime.writer_identity,
        )
        self.risk = PilotReservationGuard(
            session=session, limits=cycle.limits, load_record=lambda: CAP, state_store=cycle.cap,
            initialized_store=GcsPilotCapStateStore(self.ns.capital_state + ".initialized"),
            max_observation_gap=self.runtime.max_observation_gap, now=self.runtime.now,
        )
        result = self.risk.initialize(approval_id=cycle.limits.approval_id, facts=cycle.snapshot().risk)
        assert not result.reasons
        self.reads = 0

    def run(self):
        return run_pilot_live(signal_date=DAY, runtime=self.runtime)


def repeat_quotes(monkeypatch, pilot, session):
    """Replay each synthetic book on the next capture's own subscription IDs."""
    from interactive_brokers_platform.application import v2_pilot_quotes

    clock = SimpleNamespace(seconds=0.0)
    monkeypatch.setattr(v2_pilot_quotes, "time", SimpleNamespace(monotonic=lambda: clock.seconds))
    original = tuple(session.events)

    def sleep(seconds):
        clock.seconds += seconds
        offset = pilot.ib.client.getReqId.call_count
        session.events = [(method, req + offset, *args) for method, req, *args in original]

    pilot.runtime = replace(pilot.runtime, sleep=sleep)
