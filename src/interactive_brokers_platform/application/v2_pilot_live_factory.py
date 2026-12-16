"""One guarded execution chain for trusted pilot and isolated rehearsal runtimes."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import astuple, dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
import math
import time
from types import SimpleNamespace
from typing import Any

from ib_insync import Stock
from quant_platform_kit.common._account_run_lease import Lease
from quant_platform_kit.common.execution_state import (
    AccountSubmissionError,
    build_execution_marker_key, claim_account_owner, submission_binding_digest, submission_intent_digest,
    submission_release_digest,
)
from quant_platform_kit.common.models import ExecutionReport, OrderIntent
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_reservations import PilotOrderEvidence, reducing_sell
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
    PilotLimitError, evaluate_pilot_targets, evaluate_symbol_exposure,
)
from quant_platform_kit.risk.pilot_live_cap import PilotCapBinding, exact_decimal
from quant_platform_kit.risk.v2_policy import load_v2_policy

from .ibkr_flex_source import FlexReport
from .order_settlement import SettlementStore, track_submission
from . import v2_pilot_baseline as baselines
from .v2_pilot_day_roll import prepare_day
from .v2_pilot_bound_guard import _BoundGuard
from .v2_pilot_config import PilotRuntimeConfig, load_pilot_config
from .v2_pilot_commission_wait import read_with_commission_wait
from .v2_pilot_facts import PilotSnapshot, _ET, collect_pilot_facts
from .v2_pilot_live_outcomes import _OPEN, _REVIEW, _identity, _OrderBook, _WorkingAttempt
from .v2_pilot_status import session_state
from .v2_pilot_settlement import _grant_gate, _reconcile_pilot_orders, _release_refused
from .v2_pilot_market import read_pilot_market
from .v2_pilot_quotes import check_contract, contract_pin, qualify_pinned
from .v2_pilot_rehearsal import (
    PaperApproval, PaperIdentity, PilotCycleEvidence, PilotCycleResult, PilotNamespace,
    PilotOrderResult, PilotReconciliation,
)
from .v2_pilot_run_lease import PilotJournalStore, PilotSession, PilotStore
from .v2_pilot_runtime import (
    PilotPlan as PilotPlan, PilotRuntime as PilotRuntime, _require, _require_pilot_mode, _require_pilot_wiring,
)
from .v2_pre_submit_guard import (
    PaperPositionSnapshot, StrictPilotWiring, V2PreSubmitBlocked, V2PreSubmitGuardConfig,
    V2PreSubmitGuardedExecutionPort, validate_v2_pre_submit_guard_config,
)


# ib_insync starts orders PendingSubmit. Classes follow QPK's account journal.
_UNCONFIRMED = ("PendingSubmit", "ApiPending", "ApiPendingSubmit")
_WORKING = ("Submitted", "PreSubmitted", "Partial", "PartiallyFilled")
_REFUSED = ("Rejected", "rejected", "Cancelled", "ApiCancelled")
_MAX_ACK_TIMEOUT_SECONDS = 30.0


def build_pilot_cycle(runtime: PilotRuntime, *, run_lease: Lease | None = None) -> _PilotCycle:
    """Without an entry lease the cycle can only be inspected, never executed."""
    cycle = verified_cycle(runtime, run_lease)
    cycle.batch = cycle.control()
    cycle.read_fuse()
    return cycle


def verified_cycle(runtime: PilotRuntime, run_lease: Lease | None, *, capture_only: bool = False) -> _PilotCycle:
    r, ns, guard = runtime, runtime.namespace, runtime.guard
    _require_pilot_wiring(r, ns, guard)
    config = r.approved()
    _require_pilot_mode(r, ns, guard, config)
    _require(config.account_id == ns.account_id == guard.account_id)
    _require(ns.execution_marker.startswith("gs://") and bool(ns.execution_marker[5:].split("/")[0])
             and ns.capital_state != ns.execution_marker)
    cycle = _PilotCycle(r, config, run_lease)
    cycle.read_identity(capture_only=capture_only)
    return cycle


class _PilotSettlementStore(SettlementStore):
    """The IB receipts are outside QPK's journal write checks."""
    session: PilotSession | None = None

    def _create(self, attempt, suffix, data):
        if self.session is None:
            raise SessionGuardRejected("PILOT_RUN_LEASE_REQUIRED")
        self.session.require_writer_authority()
        return super()._create(attempt, suffix, data)


class _PilotCycle:
    def __init__(self, runtime: PilotRuntime, config: PilotRuntimeConfig, run_lease: Lease | None):
        self.run_lease = run_lease
        self.r, self.config, self.limits = runtime, config, config.limits
        self.day = runtime.now().astimezone(_ET).date()
        self.release_id = submission_release_digest(runtime.release)
        self.store = PilotJournalStore(local_dir=None, cloud_prefix_uri=runtime.namespace.execution_marker)
        self.settlement = _PilotSettlementStore(self.store, account_id=config.account_id, profile=runtime.binding.strategy_id)
        self.cap = PilotStore(runtime.namespace.capital_state)
        self.batch: PilotControlPermit | None = None
        self.orders: list[PilotOrderResult] = []
        self.reconciliation = PilotReconciliation()
        self.released = False
        self.checked_at: datetime | None = None
        self.planned = 0
        self.submitted = 0
        self.acknowledged_ids: frozenset[str] = frozenset()

    def read_identity(self, *, capture_only: bool = False) -> PaperIdentity:
        r = self.r
        observed = r.read_identity()
        live = r.guard.mode == "pilot_live"
        mode = "live" if live else "paper"
        _require(observed.broker is r.ib and observed.namespace == r.namespace and observed.account_key == r.binding.account_key
                 and observed.target_id == r.target_id and observed.gateway_mode == mode
                 and observed.permission_source == mode and observed.live_credentials is live
                 and (observed.live_write_access is live or (capture_only and live and observed.live_write_access is False))
                 and tuple(r.ib.managedAccounts()) == (self.config.account_id,),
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
        r.fuse.session_state = session_state(self.day, self.limits.calendar_version)
        return load_pilot_fuse_readback(
            source=r.fuse, expected_binding=r.binding, trade_date=self.day, now=r.now(),
        )

    def snapshot(self) -> PilotSnapshot:
        """One standalone observation, including any commission retries."""
        with self.r.open_quotes(self.limits) as self.read_quote:
            return self._snapshot()

    def _snapshot(self) -> PilotSnapshot:
        r = self.r
        return read_with_commission_wait(
            self._snapshot_once, lambda seen: self.risk.hold_pilot_observation(facts=seen.risk), r.sleep,
            r.commission_reads, r.commission_wait_seconds,
        )

    def _snapshot_once(self) -> PilotSnapshot:
        r = self.r
        self.read_identity()
        market = read_pilot_market(r.ib, limits=self.limits, read_quote=self.read_quote, utc_now=r.now, monotonic=r.monotonic)
        if market.reason:
            raise SessionGuardRejected(market.reason)
        self.market = market
        try:
            keys = dict(r.read_order_keys())
        except Exception:
            # Still deliver the NAV to the loss observer, even for an empty broker book.
            keys = None
        self.book = _OrderBook(r.ib, keys or {}, self.settlement)
        state, _ = baselines.load(r.namespace.baseline_state)
        _require(state is not None and state.staged is None and state.baseline.trade_date == self.day
                 and state.registration_sha256 == r.registration_sha256, baselines.REVIEW)
        assert state is not None
        snapshot = collect_pilot_facts(
            ib=self.book, config=self.config, baseline=state.baseline, quotes=market.quotes,
            flex_report=r.read_flex(), order_keys=self.book.keys, now=r.now(),
        )
        if keys is None:
            risk = snapshot.risk
            return replace(snapshot, risk=replace(risk, exposure=replace(risk.exposure, reconciled=False)))
        return snapshot

    def _guard(self, intent_id: str) -> _BoundGuard:
        r, profile = self.r, self.r.binding.strategy_id
        if self.run_lease is None:
            raise SessionGuardRejected("PILOT_RUN_LEASE_REQUIRED")
        session = PilotSession(
            self.store, broker="ibkr", account_id=self.config.account_id, owner_id=profile, profile=profile,
            intent_id=intent_id, release_id=self.release_id, clock=r.now,
            writer_identity=r.writer_identity, run_lease=self.run_lease,
        )
        session.require_writer_authority()
        self.settlement.session = session
        guard = _BoundGuard(
            session=session, limits=self.limits, load_record=lambda: r.read_document("pilot-live-cap.v1"),
            state_store=self.cap, max_observation_gap=r.max_observation_gap, now=r.now,
            initialized_store=PilotStore(r.namespace.capital_state + ".initialized", session),
        )
        guard.working = r._working
        return guard

    def _observe(self) -> None:
        try:
            self.current = self._snapshot()
        except SessionGuardRejected:
            raise
        except Exception as exc:
            self.risk.record_observation_gap()
            raise PilotCapRejected("PILOT_FACTS_INCOMPLETE", _REVIEW) from exc
        self.reconciliation = PilotReconciliation(orders="unresolved", fills="unresolved")
        self.reconciliation = _reconcile_pilot_orders(
            self.risk, self.current.risk, self.r._working, self.book,
        )
        # A cycle that released a reservation is settle-only: it never requests a grant.
        self.released = self.released or self.reconciliation.orders == "settled"

    def _wire(self, signal_date: date, plan: PilotPlan) -> None:
        r = self.r
        self.weights = dict(plan.targets)
        metadata = dict(signal_date=signal_date.isoformat(), trade_date=self.day.isoformat(),
                        allocation={symbol: str(weight) for symbol, weight in self.weights.items()})
        self.risk = self._guard(submission_intent_digest(metadata, r.binding.strategy_id))
        self.session_port = SessionGuardedExecutionPort(self, now=r.now)
        self.port = V2PreSubmitGuardedExecutionPort(
            self.session_port, r.guard, r.read_halt, r.read_heartbeats, self.read_scaling,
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
        self.risk.session.require_writer_authority()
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
        status = self.reconciliation.orders
        _require(status == "matched", _OPEN if status == "open" else _REVIEW)
        price = exact_decimal(order.limit_price, "price")
        _require(price == Decimal(str(float(price))), "ORDER_INVALID")
        order = replace(order, account_id=self.config.account_id, quantity=int(order.quantity), limit_price=float(price))
        self.pin = contract_pin(self.limits, order.symbol)
        try:
            self.contract = qualify_pinned(self.r.ib, order.symbol, self.pin)
        except PilotLimitError:
            raise SessionGuardRejected("PILOT_CONTRACT_INVALID") from None
        return order

    def _final(self, order: OrderIntent) -> None:
        r = self.r
        _require(r.approved() == self.config)
        self.current = self._snapshot()
        facts = self.current.risk
        self.risk.require_bound(reservation_id=self.risk.reservation_id, grant=self.risk.grant, facts=facts)
        self._check_order(order, bound=True)
        scaling = self.read_scaling()
        _require(isinstance(scaling, CapitalScalingDecision) and not scaling.state.hold
                 and scaling.lambda_eff == self.scaling.lambda_eff and scaling.action == self.scaling.action
                 and scaling.new_money_to_risk == self.scaling.new_money_to_risk, "OD12_DECISION_CHANGED")
        self.fuse = self.read_fuse()
        self.permit = self.control()

        def require_open_and_authorized() -> None:
            self.session_port.require_open_now()
            self.risk.session.require_writer_authority()

        now = self.port.require_final_health(order, require_open_and_authorized)
        require_pilot_fuse(evidence=self.fuse, trade_date=self.day, now=now)
        _require(abs(now - self.permit.as_of) <= timedelta(seconds=DEFAULT_TIMEOUT_SECONDS),
                 "PILOT_CONTROL_UNAVAILABLE")
        _require(self.limits.cap_record.signed_at <= now < self.limits.cap_record.valid_until)
        _require(0 <= (now - facts.account.observed_at).total_seconds() <= self.limits.max_facts_age_seconds,
                 "FACTS_STALE")
        reason = self.market.recheck(now) if self.market.recheck else "PILOT_CLOCK_INVALID"
        if reason:
            raise SessionGuardRejected(reason)
        try:
            check_contract(self.contract, order.symbol, self.pin)
        except PilotLimitError:
            raise SessionGuardRejected("PILOT_CONTRACT_INVALID") from None
        # Blocking reads can invalidate streams after the snapshot captured its prices.
        try:
            for symbol in self.limits.allowed_symbols:
                self.read_quote(symbol)
        except PilotLimitError as exc:
            raise SessionGuardRejected(exc.code) from exc
        self.checked_at = now

    def _await_ack(self, trade: Any) -> None:
        """Pump the SDK until the broker confirms; a deadline raises (unknown, reserved, no resend)."""
        r = self.r
        limit = min(max(float(r.ack_timeout_seconds), 0.0), _MAX_ACK_TIMEOUT_SECONDS)
        deadline = r.monotonic() + limit
        while trade.orderStatus.status in _UNCONFIRMED:
            remaining = deadline - r.monotonic()
            if remaining <= 0 or not r.ib.waitOnUpdate(timeout=remaining):
                raise TimeoutError("broker_ack_timeout")

    def submit_order(self, order: OrderIntent) -> ExecutionReport:
        """Called only inside QPK dispatch, with the exact reserved intent."""
        r = self.r
        contract = self.contract

        def qualified(candidate: Stock) -> list[Stock]:
            _require(candidate is contract and contract.symbol == order.symbol, "PILOT_CONTRACT_INVALID")
            return [contract]

        def pre_place() -> None:
            try:
                self._final(order)
            except (SessionGuardRejected, AccountSubmissionError):
                raise
            except PilotCapRejected as exc:
                raise SessionGuardRejected(exc.reasons[0]) from exc
            except (PilotControlRejected, PilotFuseRejected) as exc:
                raise SessionGuardRejected(exc.reason) from exc
            except V2PreSubmitBlocked as exc:
                raise SessionGuardRejected(exc.reason_codes[0]) from exc
            except Exception as exc:
                raise SessionGuardRejected("PILOT_FACTS_INCOMPLETE") from exc

        def place(contract, broker_order):
            attempt_id = self.risk.grant.attempt_id
            broker_order.orderRef = attempt_id
            self.submitted += 1
            trade = None
            try:
                trade = r.ib.placeOrder(contract, broker_order)
                self._await_ack(trade)
            finally:
                # Persist before report normalization or order binding can fail.
                # Even a timeout has an explicit empty receipt. A missing write
                # must never be mistaken for one on restart.
                submitted = trade.order if trade is not None else broker_order
                executions = [f.execution for f in getattr(trade, "fills", ())]
                self.acknowledged_ids = frozenset(ex.execId for ex in executions)
                self.settlement._create(attempt_id, "pilot_ack", {
                    "account": submitted.account, "order_ref": submitted.orderRef,
                    "identities": [list(_identity(row)) for row in
                                   (submitted, getattr(trade, "orderStatus", None), *executions)],
                    "execution_ids": sorted(self.acknowledged_ids),
                })
            if trade is None or getattr(trade.orderStatus, "filled", None) is None:
                raise ValueError(_REVIEW)
            return trade

        def submit(ib: Any) -> ExecutionReport:
            report = submit_order_intent(
                SimpleNamespace(qualifyContracts=qualified, placeOrder=ib.placeOrder), order,
                account_id=self.config.account_id, wait_seconds=0, stock_factory=lambda *_: contract, pre_place_check=pre_place,
            )
            if report.average_fill_price is not None and not math.isfinite(report.average_fill_price):
                return replace(report, average_fill_price=None)
            return report

        before = self.submitted
        try:
            report = track_submission(
                SimpleNamespace(client=r.ib.client, placeOrder=place), order, store=self.settlement,
                attempt_id=self.risk.grant.attempt_id, source_run_id=self.risk.session.intent_id, clock=r.now,
                submit=submit,
            )
            # SettlementStore uses IB's numeric ID. The account journal needs
            # the client scope too, since IB can reuse the number across clients.
            if report.broker_order_id:
                report = replace(report, broker_order_id=f"{r.ib.client.clientId}:{report.broker_order_id}")
            return report
        except SessionGuardRejected as exc:
            if self.submitted != before:
                # Dispatch treats this exception type as proof of non-submission.
                raise RuntimeError(_REVIEW) from exc
            raise

    def _start(self, signal_date: date) -> PilotCycleResult:
        r = self.r
        _require(self.batch is not None)
        _require(type(signal_date) is date and signal_date <= self.day, "INVALID_SIGNAL_DATE")
        # Observation uses the account journal without creating an order intent or grant.
        self.risk = self._guard(submission_binding_digest({"observe": r.approval_id, "day": self.day.isoformat()}))
        if result := prepare_day(r, self.config, self.risk, self.day):
            return result
        result = None
        try:
            with r.open_quotes(self.limits) as self.read_quote:
                result = self._execute(signal_date)
        except Exception:
            # A disconnect can also break cancellation after an unknown submission.
            if result is None or result.status != "unknown":
                raise
        return result

    def _execute(self, signal_date: date) -> PilotCycleResult:
        r = self.r
        self._observe()
        if self.released:
            return PilotCycleResult("completed", (), self._evidence(()))
        self.read_scaling = r.build_scaling_reader()
        self.scaling = self.read_scaling()
        _require(isinstance(self.scaling, CapitalScalingDecision) and self.scaling.lambda_eff is not None,
                 "OD12_NO_NEW_RISK")
        plan = r.plan(signal_date, self.current, self.limits, self.scaling)
        if "PILOT_ALL_ZERO_TARGETS" in plan.reason_codes:
            return PilotCycleResult("blocked", plan.reason_codes, self._evidence(plan.reason_codes))
        self.planned = len(plan.orders)
        targets = evaluate_pilot_targets(
            targets=plan.targets, frozen_targets=plan.frozen_targets, is_valid=plan.is_valid,
            reason_codes=plan.reason_codes, target_id=r.target_id, risk_tier=r.risk_tier,
            limits=self.limits, now=r.now(),
        )
        if not targets.allowed:
            raise PilotCapRejected(*targets.reasons)
        self._wire(signal_date, plan)
        if not plan.orders:
            _require(self.reconciliation.orders != "unresolved", _REVIEW)
        orders = plan.orders
        state = self.risk.read_state()
        if state.daily_latched_at or state.max_loss_latched_at:
            orders = sorted(orders, key=lambda item: not reducing_sell(item, self.current.risk, state.pending))
        for index, order in enumerate(orders):
            if index:
                self.control()
                self._observe()
                if self.released:
                    return PilotCycleResult("completed", (), self._evidence(()))
            order = self._prepare(order)
            if not index:
                self._claim(signal_date)
            self.checked_at = None
            failure = self._dispatch(order)
            if failure is not None:
                return failure
        return PilotCycleResult("completed", (), self._evidence(()))

    def _dispatch(self, order: OrderIntent) -> PilotCycleResult | None:
        """Submit one order; return a blocking result for a refusal or unknown outcome, else None."""
        # The only grant request of the pilot cycle (inside port.submit_order) sits behind this gate.
        _grant_gate(
            self.risk, released=self.released, orders=self.reconciliation.orders, order=order, facts=self.current.risk,
        )
        before = self.submitted
        try:
            report = self.port.submit_order(order)
        except SessionGuardRejected as exc:
            return self._refused(exc)
        except Exception:
            if self.submitted == before:
                raise
            report = None
        status = report.status if report else None
        if status in _WORKING:
            grant = self.risk.grant
            self.r._working[grant.attempt_id] = _WorkingAttempt(self.risk.session, grant, self.acknowledged_ids)
        elif status in _REFUSED:
            # Journal is TERMINAL: keep the true status and stop; the next observation settles it.
            return self._failed_order(status, ("PILOT_BROKER_ORDER_TERMINAL",))
        elif status != "Filled":
            return self._failed_order("Unknown", (_REVIEW,))
        self._record(status)
        return None

    def _refused(self, exc: SessionGuardRejected) -> PilotCycleResult:
        reasons = exc.__cause__.reasons if isinstance(exc.__cause__, PilotCapRejected) else (exc.reason,)
        grant = self.risk.grant
        try:
            _release_refused(
                self.risk, self.current.risk, self.risk.reservation_id,
                PilotOrderEvidence(grant.attempt_id, None, f"{grant.intent_id}/{grant.order_sha256}"),
            )
        except PilotCapRejected as refusal:
            reasons = tuple(dict.fromkeys((*reasons, *refusal.reasons)))
        return self._failed_order("Rejected", reasons)

    def _failed_order(self, outcome: str, reasons: tuple[str, ...]) -> PilotCycleResult:
        try:
            self._record(outcome)
            evidence = self._evidence(reasons)
        except PilotCapRejected as exc:
            reasons = tuple(dict.fromkeys((*reasons, *exc.reasons)))
            evidence = None
        return PilotCycleResult("unknown" if outcome == "Unknown" else "blocked", reasons, evidence)

    def _record(self, status: str) -> None:
        try:
            version = self.cap.load()[1]
        except Exception as exc:
            raise PilotCapRejected("STATE_UNAVAILABLE") from exc
        self.orders.append(PilotOrderResult(
            (("risk", "rejected" if status == "Rejected" else "allowed"),),
            str(version), self.risk.reservation_id, self.risk.grant.attempt_id,
            str(self.permit.stop_revision) if self.checked_at else None, self.checked_at, status,
        ))

    def _evidence(self, alerts: tuple[str, ...]) -> PilotCycleEvidence:
        facts, offset = self.current.risk, self.market.clock_offset
        checked = self.checked_at
        unresolved = len(self.risk.read_state().pending)
        return PilotCycleEvidence(
            self.risk.session.intent_id, self.day, self.planned, len(self.orders), self.submitted,
            sum(o.outcome == "Rejected" for o in self.orders),
            facts.continuous_since, facts.account.observed_at,
            max((checked - q.as_of).total_seconds() for q in self.market.quotes.values()) if checked else None,
            offset.total_seconds() if offset is not None else None, self.fuse.generated_at if checked else None,
            tuple(self.orders), unresolved, self.reconciliation, alerts,
        )

    def run(self, *, signal_date: date, approval: PaperApproval, guard: V2PreSubmitGuardConfig) -> PilotCycleResult:
        _require(guard == self.r.guard and approval == self.r.paper_approval)
        return self.execute(signal_date)

    def execute(self, signal_date: date) -> PilotCycleResult:
        try:
            return self._start(signal_date)
        except PilotLimitError as exc:
            return PilotCycleResult("blocked", (exc.code,), None)
        except PilotCapRejected as exc:
            try:
                evidence = self._evidence(exc.reasons) if self.reconciliation.orders == "unresolved" else None
            except PilotCapRejected as unavailable:
                return PilotCycleResult("blocked", tuple(dict.fromkeys((*exc.reasons, *unavailable.reasons))), None)
            return PilotCycleResult("blocked", exc.reasons, evidence)
        except AccountSubmissionError:
            status = "unknown" if self.submitted else "blocked"
            return PilotCycleResult(status, ("PILOT_WRITER_AUTHORITY_UNAVAILABLE",), None)
        except V2PreSubmitBlocked as exc:
            return PilotCycleResult("blocked", exc.reason_codes, None)
        except (PilotControlRejected, PilotFuseRejected, SessionGuardRejected) as exc:
            return PilotCycleResult("blocked", (exc.reason,), None)
