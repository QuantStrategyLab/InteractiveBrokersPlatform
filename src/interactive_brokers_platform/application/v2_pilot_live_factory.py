"""One guarded execution chain for trusted pilot and isolated rehearsal runtimes."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import astuple, dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
import time
from types import SimpleNamespace
from typing import Any

from ib_insync import Stock
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common.execution_state import (
    AccountSubmissionGrant, AccountSubmissionSession, ExecutionMarkerStore,
    build_execution_marker_key, claim_account_owner, submission_binding_digest, submission_intent_digest,
    submission_release_digest,
)
from quant_platform_kit.common.models import ExecutionReport, OrderIntent
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard
from quant_platform_kit.common.runtime_control_client import (
    DEFAULT_TIMEOUT_SECONDS, PilotControlPermit, PilotControlRejected, require_pilot_runtime_control,
)
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardedExecutionPort, SessionGuardRejected
from quant_platform_kit.ibkr.execution import submit_order_intent
from quant_platform_kit.risk.capital_scaling import CapitalScalingDecision
from quant_platform_kit.risk.fuse_readback_store import (
    PilotFuseRejected, PilotFuseSource, load_pilot_fuse_readback, require_pilot_fuse,
)
from quant_platform_kit.risk.pilot_execution_limits import (
    PilotExecutionLimits, evaluate_pilot_targets, evaluate_symbol_exposure,
)
from quant_platform_kit.risk.pilot_live_cap import PilotCapBinding, exact_decimal
from quant_platform_kit.risk.v2_policy import load_v2_policy

from .ibkr_flex_source import FlexReport
from .order_settlement import SettlementStore, track_submission
from .v2_pilot_config import PilotRuntimeConfig, load_pilot_config
from .v2_pilot_facts import OrderKeys, PilotBaseline, PilotSnapshot, collect_pilot_facts
from .v2_pilot_market import BrokerQuote, read_pilot_market
from .v2_pilot_rehearsal import (
    PaperApproval, PaperIdentity, PilotCycleEvidence, PilotCycleResult, PilotNamespace,
    PilotOrderResult, PilotReconciliation,
)
from .v2_pre_submit_guard import (
    PaperPositionSnapshot, StrictPilotWiring, V2PreSubmitBlocked, V2PreSubmitGuardConfig,
    V2PreSubmitGuardedExecutionPort, validate_v2_pre_submit_guard_config,
)


@dataclass(frozen=True)
class PilotPlan:
    """Output of the protected frozen planner, including its original validity."""
    frozen_targets: Mapping[str, Decimal]
    targets: Mapping[str, Decimal]
    is_valid: bool
    reason_codes: tuple[str, ...]
    orders: tuple[OrderIntent, ...]


@dataclass(frozen=True, repr=False)
class PilotRuntime:
    """Deployment inputs. Only the scheduler supplies the signal date."""
    guard: V2PreSubmitGuardConfig
    namespace: PilotNamespace
    binding: PilotCapBinding
    accounts_by_key: Mapping[str, str]
    target_id: str
    approval_id: str
    risk_tier: str
    release: Mapping[str, Any]
    read_document: Callable[[str], str]
    ib: Any
    read_identity: Callable[[], PaperIdentity]
    baseline: PilotBaseline
    read_flex: Callable[[], FlexReport]
    read_order_keys: Callable[[], OrderKeys]
    read_quote: Callable[[str], BrokerQuote]
    read_halt: Callable[[], object]
    read_heartbeats: Callable[[], Sequence[object]]
    read_scaling: Callable[[], CapitalScalingDecision]
    plan: Callable[[date, PilotSnapshot, PilotExecutionLimits, CapitalScalingDecision], PilotPlan]
    fuse: PilotFuseSource
    max_observation_gap: timedelta
    now: Callable[[], datetime]
    monotonic: Callable[[], float] = time.monotonic
    control_env: Mapping[str, str] | None = None
    paper_permit: Callable[[], PilotControlPermit] | None = None
    paper_approval: PaperApproval | None = None
    live_namespace: PilotNamespace | None = None

    def approved(self) -> PilotRuntimeConfig:
        return load_pilot_config(
            read_approved_document=self.read_document, binding=self.binding, accounts_by_key=self.accounts_by_key,
            ib_gateway_mode=self.read_identity().gateway_mode, target_id=self.target_id, risk_tier=self.risk_tier,
            approval_id=self.approval_id, spec=load_v2_policy(), now=self.now(),
        )


def _require(ok: bool, reason: str = "PILOT_APPROVAL_INVALID") -> None:
    if not ok:
        raise SessionGuardRejected(reason)


class _BoundGuard(PilotReservationGuard):
    """Retain the grant for the second binding check inside this synchronous dispatch."""
    grant: AccountSubmissionGrant
    reservation_id: str

    def bind_submission(self, *, reservation_id: str, grant: AccountSubmissionGrant) -> None:
        super().bind_submission(reservation_id=reservation_id, grant=grant)
        self.grant, self.reservation_id = grant, reservation_id


def _require_pilot_wiring(r: PilotRuntime, ns: PilotNamespace, guard) -> None:
    _require(not validate_v2_pre_submit_guard_config(guard))
    _require(isinstance(r.fuse, PilotFuseSource) and isinstance(r.baseline, PilotBaseline)
             and isinstance(ns, PilotNamespace) and all(key and key == key.strip() for key in astuple(ns)))
    _require(all(callable(fn) for fn in (
        r.read_document, r.read_identity, r.read_flex, r.read_order_keys, r.read_quote, r.read_halt,
        r.read_heartbeats, r.read_scaling, r.plan, r.now, r.monotonic, r.fuse.gcs_reader,
    )))
    _require(all(callable(getattr(r.ib, method, None)) for method in (
        "managedAccounts", "reqCurrentTime", "reqPositions", "reqAllOpenOrders", "reqExecutions",
        "fills", "reqAccountUpdates", "openTrades", "qualifyContracts", "placeOrder",
    )))
    event = getattr(r.ib, "accountValueEvent", None)
    _require(callable(getattr(event, "connect", None)) and callable(getattr(event, "disconnect", None)))
    _require(r.max_observation_gap > timedelta(0) and r.ib.RequestTimeout > 0)
    _require({"ibkr_gateway", "market_data", "vps_probe"} <= set(guard.required_heartbeat_sources)
             and not guard.allow_degraded_heartbeat)


def _require_pilot_mode(r: PilotRuntime, ns: PilotNamespace, guard, config: PilotRuntimeConfig) -> None:
    if guard.mode == "pilot_live":
        _require(guard.pilot_live_enabled and r.control_env is not None and r.paper_permit is None)
    else:
        approval = r.paper_approval
        _require(guard.paper_enabled and r.control_env is None and callable(r.paper_permit)
                 and isinstance(approval, PaperApproval) and approval.service_name == guard.service_name
                 and approval.namespace == ns and approval.limits == config.limits
                 and r.live_namespace is not None and ns.isolated_from(r.live_namespace))


def build_pilot_cycle(runtime: PilotRuntime) -> _PilotCycle:
    r, ns, guard = runtime, runtime.namespace, runtime.guard
    _require_pilot_wiring(r, ns, guard)
    config = r.approved()
    _require_pilot_mode(r, ns, guard, config)
    _require(config.account_id == ns.account_id == guard.account_id == r.baseline.account_id)
    _require(ns.execution_marker.startswith("gs://") and bool(ns.execution_marker[5:].split("/")[0])
             and ns.capital_state != ns.execution_marker)
    cycle = _PilotCycle(r, config)
    cycle.read_identity()
    cycle.batch = cycle.control()
    cycle.read_fuse()
    return cycle


class _PilotCycle:
    def __init__(self, runtime: PilotRuntime, config: PilotRuntimeConfig):
        self.r, self.config, self.limits = runtime, config, config.limits
        self.day = runtime.baseline.trade_date
        self.release_id = submission_release_digest(runtime.release)
        self.store = ExecutionMarkerStore(local_dir=None, cloud_prefix_uri=runtime.namespace.execution_marker)
        self.cap = GcsPilotCapStateStore(runtime.namespace.capital_state)
        self.batch: PilotControlPermit | None = None
        self.orders: list[PilotOrderResult] = []

    def read_identity(self) -> PaperIdentity:
        r = self.r
        observed = r.read_identity()
        live = r.guard.mode == "pilot_live"
        mode = "live" if live else "paper"
        _require(observed.namespace == r.namespace and observed.account_key == r.binding.account_key
                 and observed.target_id == r.target_id and observed.gateway_mode == mode
                 and observed.permission_source == mode and observed.live_credentials is live
                 and observed.live_write_access is live and tuple(r.ib.managedAccounts()) == (self.config.account_id,),
                 "PILOT_IDENTITY_MISMATCH")
        return observed

    def control(self) -> PilotControlPermit:
        r, batch = self.r, self.batch
        if r.control_env is not None:
            return require_pilot_runtime_control(
                platform="ibkr", account=r.binding.account_key, expected_target_id=r.target_id,
                expected_profile=r.binding.strategy_id, expected_risk_tier=r.risk_tier,
                env=r.control_env, batch=batch, now=r.now(),
            )
        # QRS's live endpoint cannot authorize a PAPER order.
        if r.paper_permit is None:
            raise PilotControlRejected()
        permit = r.paper_permit()
        if (not isinstance(permit, PilotControlPermit)
                or abs(r.now() - permit.as_of) > timedelta(seconds=DEFAULT_TIMEOUT_SECONDS)
                or permit.updated_at > permit.as_of or min(permit.revision, permit.stop_revision) < 1
                or (permit.platform, permit.account, permit.target_id, permit.strategy_profile, permit.risk_tier)
                != ("ibkr", r.binding.account_key, r.target_id, r.binding.strategy_id, r.risk_tier)
                or (batch and (permit.revision, permit.risk_revision, permit.stop_revision, permit.updated_at)
                    != (batch.revision, batch.risk_revision, batch.stop_revision, batch.updated_at))):
            raise PilotControlRejected()
        return permit

    def read_fuse(self):
        r = self.r
        _require(r.fuse.uri == self.limits.fuse_source and r.fuse.calendar_version == self.limits.calendar_version
                 and r.fuse.max_fuse_age_seconds <= self.limits.max_fuse_age_seconds)
        return load_pilot_fuse_readback(
            source=r.fuse, expected_binding=r.binding, trade_date=self.day, now=r.now(),
        )

    def snapshot(self) -> PilotSnapshot:
        r = self.r
        self.read_identity()
        market = read_pilot_market(r.ib, limits=self.limits, read_quote=r.read_quote, utc_now=r.now, monotonic=r.monotonic)
        if market.reason:
            raise SessionGuardRejected(market.reason)
        self.market = market
        return collect_pilot_facts(
            ib=r.ib, config=self.config, baseline=r.baseline, quotes=market.quotes,
            flex_report=r.read_flex(), order_keys=r.read_order_keys(), now=r.now(),
        )

    def _guard(self, intent_id: str) -> _BoundGuard:
        r, profile = self.r, self.r.binding.strategy_id
        session = AccountSubmissionSession(
            self.store, broker="ibkr", account_id=self.config.account_id, owner_id=profile, profile=profile,
            intent_id=intent_id, release_id=self.release_id, clock=r.now,
        )
        return _BoundGuard(
            session=session, limits=self.limits, load_record=lambda: r.read_document("pilot-live-cap.v1"),
            state_store=self.cap, max_observation_gap=r.max_observation_gap, now=r.now,
        )

    def _observe(self) -> None:
        self.current = self.snapshot()
        observation = self.risk.observe_pilot_risk(facts=self.current.risk)
        if observation.reasons:
            raise PilotCapRejected(*observation.reasons)

    def _wire(self, signal_date: date, plan: PilotPlan) -> None:
        r = self.r
        self.weights = dict(plan.targets)
        metadata = dict(signal_date=signal_date.isoformat(), trade_date=self.day.isoformat(),
                        allocation={symbol: str(weight) for symbol, weight in self.weights.items()})
        self.risk = self._guard(submission_intent_digest(metadata, r.binding.strategy_id))
        self.session_port = SessionGuardedExecutionPort(self, now=r.now)
        self.port = V2PreSubmitGuardedExecutionPort(
            self.session_port, r.guard, r.read_halt, r.read_heartbeats, r.read_scaling,
            load_paper_positions=lambda: PaperPositionSnapshot(
                self.current.risk.account.observed_at, self.current.risk.account.sellable,
            ),
            now=r.now, strict_pilot=StrictPilotWiring(self.risk, lambda _: self.current.risk),
        )

    def _claim(self, signal_date: date) -> None:
        profile, account = self.r.binding.strategy_id, self.config.account_id
        self.risk.session.require_writer_authority()
        owner = claim_account_owner(self.store, broker="ibkr", account_id=account, owner_id=profile)
        key = build_execution_marker_key(
            platform="ibkr", strategy_profile=profile, account_scope=account,
            execution_mode="live" if self.r.guard.mode == "pilot_live" else "paper",
            signal_date=signal_date, effective_date=self.day,
        )
        _require(owner.allowed and self.store.claim_marker(key), "PILOT_EXECUTION_CLAIM_DENIED")

    def _check_order(self, order: OrderIntent, *, bound: bool) -> None:
        state = self.risk.read_state()
        facts, limits = self.current.risk, self.limits
        uncovered = [p.order for p in state.pending if p.working is None
                     and not (bound and p.reservation_id == self.risk.reservation_id)]
        decision = evaluate_symbol_exposure(
            order=order, facts=facts.exposure, pending=uncovered, limits=limits, now=self.r.now(),
        )
        if not decision.allowed or decision.notional_bound is None:
            raise PilotCapRejected(*decision.reasons)
        quote = facts.exposure.quotes[order.symbol]
        price = exact_decimal(order.limit_price, "price")
        if quote.ask is None:
            raise SessionGuardRejected("PILOT_QUOTE_INVALID")
        mid = (quote.bid + quote.ask) / 2
        _require(abs(price - mid) * 10000 <= mid * limits.max_limit_deviation_bps,
                 "PILOT_LIMIT_DEVIATION")
        # Use V2's whole-share floor and the same trusted ask as the exposure guard.
        exposure, symbol = facts.exposure, order.symbol
        target = exposure.nav_usd * self.weights.get(symbol, Decimal(0)) // quote.ask
        held = exposure.holdings.get(symbol, Decimal(0))
        remaining = target - held if order.side == "buy" else held - target
        # Unfilled orders consume room on their own side. Never assume an opposite fill.
        for pending in (*exposure.working, *uncovered):
            if pending.symbol == symbol:
                _require(pending.side == order.side, "PILOT_TARGET_MISMATCH")
                remaining -= pending.quantity
        _require(remaining == order.quantity, "PILOT_TARGET_MISMATCH")
        buys = sum((p.notional_bound for p in uncovered if p.side == "buy"), Decimal(0))
        if order.side == "buy":
            buys += decision.notional_bound
            _require(buys + len(uncovered) * limits.fee_buffer_usd <= self.current.available_settled_cash_usd,
                     "PILOT_SETTLED_CASH")
        capital = exact_decimal(facts.account.deployed_capital, "capital") + buys
        _require(capital <= limits.cap_record.max_capital, "PILOT_CAP_LIMIT")
        if bound:
            item = next(p for p in state.pending if p.reservation_id == self.risk.reservation_id)
            _require(decision.notional_bound <= item.order.notional_bound, "PILOT_RESERVATION_EXCEEDED")

    def _prepare(self, order: OrderIntent) -> OrderIntent:
        self._check_order(order, bound=False)
        price = exact_decimal(order.limit_price, "price")
        _require(price == Decimal(str(float(price))), "ORDER_INVALID")
        order = replace(order, account_id=self.config.account_id, quantity=int(order.quantity), limit_price=float(price))
        try:
            contract, = self.r.ib.qualifyContracts(Stock(order.symbol, "SMART", "USD"))
        except Exception:
            raise SessionGuardRejected("PILOT_CONTRACT_INVALID") from None
        _require(isinstance(contract, Stock) and contract.conId > 0 and contract.symbol == order.symbol
                 and contract.secType == "STK" and contract.currency == "USD", "PILOT_CONTRACT_INVALID")
        self.contract = contract
        return order

    def _final(self, order: OrderIntent) -> None:
        r = self.r
        _require(r.approved() == self.config)
        self.current = self.snapshot()
        facts = self.current.risk
        # TODO(PR-7b): carry definitive pre-place refusals through settlement and reconcile the reservation.
        self.risk.require_bound(reservation_id=self.risk.reservation_id, grant=self.risk.grant, facts=facts)
        self._check_order(order, bound=True)
        scaling = r.read_scaling()
        _require(isinstance(scaling, CapitalScalingDecision) and not scaling.state.hold
                 and scaling.lambda_eff == self.scaling.lambda_eff and scaling.action == self.scaling.action
                 and scaling.new_money_to_risk == self.scaling.new_money_to_risk, "OD12_DECISION_CHANGED")
        self.fuse = self.read_fuse()
        self.permit = self.control()
        now = self.port.require_final_health(order, self.session_port.require_open_now)
        require_pilot_fuse(evidence=self.fuse, trade_date=self.day, now=now)
        _require(abs(now - self.permit.as_of) <= timedelta(seconds=DEFAULT_TIMEOUT_SECONDS),
                 "PILOT_CONTROL_UNAVAILABLE")
        _require(self.limits.cap_record.signed_at <= now < self.limits.cap_record.valid_until)
        _require(0 <= (now - facts.account.observed_at).total_seconds() <= self.limits.max_facts_age_seconds,
                 "FACTS_STALE")
        reason = self.market.recheck(now) if self.market.recheck else "PILOT_CLOCK_INVALID"
        if reason:
            raise SessionGuardRejected(reason)
        self.checked_at = now

    def submit_order(self, order: OrderIntent) -> ExecutionReport:
        """Called only inside QPK dispatch, with the exact reserved intent."""
        r = self.r
        contract = self.contract

        def qualified(candidate: Stock) -> list[Stock]:
            _require(candidate is contract and contract.symbol == order.symbol, "PILOT_CONTRACT_INVALID")
            return [contract]

        return track_submission(
            r.ib, order, store=SettlementStore(self.store, account_id=self.config.account_id,
                                              profile=r.binding.strategy_id),
            attempt_id=self.risk.grant.attempt_id, source_run_id=self.risk.session.intent_id, clock=r.now,
            submit=lambda ib: submit_order_intent(
                SimpleNamespace(qualifyContracts=qualified, placeOrder=ib.placeOrder), order,
                account_id=self.config.account_id, stock_factory=lambda *_: contract,
                pre_place_check=lambda: self._final(order),
            ),
        )

    def _execute(self, signal_date: date) -> PilotCycleResult:
        r = self.r
        _require(type(signal_date) is date and signal_date <= self.day, "INVALID_SIGNAL_DATE")
        # Observation uses the account journal without creating an order intent or grant.
        self.risk = self._guard(submission_binding_digest({"observe": r.approval_id, "day": self.day.isoformat()}))
        self._observe()
        self.scaling = r.read_scaling()
        _require(isinstance(self.scaling, CapitalScalingDecision) and self.scaling.lambda_eff is not None,
                 "OD12_NO_NEW_RISK")
        plan = r.plan(signal_date, self.current, self.limits, self.scaling)
        targets = evaluate_pilot_targets(
            targets=plan.targets, frozen_targets=plan.frozen_targets, is_valid=plan.is_valid,
            reason_codes=plan.reason_codes, target_id=r.target_id, risk_tier=r.risk_tier,
            limits=self.limits, now=r.now(),
        )
        if not targets.allowed:
            raise PilotCapRejected(*targets.reasons)
        self._wire(signal_date, plan)
        for index, order in enumerate(plan.orders):
            if index:
                self.control()
                self._observe()
            order = self._prepare(order)
            if not index:
                self._claim(signal_date)
            report = self.port.submit_order(order)
            self.orders.append(PilotOrderResult(
                (("risk", "allowed"),), str(self.cap.load()[1]), self.risk.reservation_id,
                self.risk.grant.attempt_id, str(self.permit.stop_revision), self.checked_at, report.status,
            ))
            if report.status not in ("Submitted", "PreSubmitted", "Filled", "PartiallyFilled"):
                return PilotCycleResult("unknown", ("PILOT_RECONCILIATION_REQUIRED",), None)
        facts, offset = self.current.risk, self.market.clock_offset
        evidence = PilotCycleEvidence(
            self.risk.session.intent_id, self.day, len(plan.orders), len(self.orders), len(self.orders), 0,
            facts.continuous_since, facts.account.observed_at,
            max((self.checked_at - q.as_of).total_seconds() for q in self.market.quotes.values()) if self.orders else None,
            offset.total_seconds() if offset is not None else None, self.fuse.generated_at if self.orders else None,
            tuple(self.orders), len(self.risk.read_state().pending), PilotReconciliation(), (),
        )
        return PilotCycleResult("completed", (), evidence)

    def run(self, *, signal_date: date, approval: PaperApproval, guard: V2PreSubmitGuardConfig) -> PilotCycleResult:
        _require(guard == self.r.guard and approval == self.r.paper_approval)
        return self.execute(signal_date)

    def execute(self, signal_date: date) -> PilotCycleResult:
        try:
            return self._execute(signal_date)
        except PilotCapRejected as exc:
            return PilotCycleResult("blocked", exc.reasons, None)
        except V2PreSubmitBlocked as exc:
            return PilotCycleResult("blocked", exc.reason_codes, None)
        except (PilotControlRejected, PilotFuseRejected, SessionGuardRejected) as exc:
            return PilotCycleResult("blocked", (exc.reason,), None)
