"""One guarded execution chain for trusted pilot and isolated rehearsal runtimes."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from quant_platform_kit.common._account_run_lease import Lease
from quant_platform_kit.common._pilot_schedule import sleeve
from quant_platform_kit.common.execution_state import (
    AccountSubmissionError, build_execution_marker_key, claim_account_owner, submission_binding_digest,
    submission_intent_digest, submission_release_digest,
)
from quant_platform_kit.common.models import ExecutionReport, OrderIntent
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_reservations import PilotOrderEvidence, blocking
from quant_platform_kit.common.runtime_control_client import (
    PilotControlPermit, PilotControlRejected, require_pilot_runtime_control,
)
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardedExecutionPort, SessionGuardRejected
from quant_platform_kit.risk.capital_scaling import CapitalScalingDecision
from quant_platform_kit.risk.fuse_readback_store import PilotFuseEvidence, PilotFuseRejected
from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError, evaluate_pilot_targets

from . import v2_pilot_baseline as baselines
from .v2_pilot_day_roll import prepare_day
from .v2_pilot_automatic import sized
from .v2_pilot_signal_state import load_signal
from .v2_pilot_decision import PilotPlanning
from .v2_pilot_bound_guard import _BoundGuard
from .v2_pilot_children import CANCEL_OUTCOME, CANCEL_REQUEST, CHILD_LIMIT, MAX_CHILDREN, ordinary_child
from .v2_pilot_config import PilotRuntimeConfig
from .v2_pilot_commission_wait import read_with_commission_wait
from .v2_pilot_facts import PilotSnapshot, _ET, collect_pilot_facts
from .v2_pilot_live_orders import check_cancel_stops, final_check, final_cancel, prepare_order, submit_reserved
from .v2_pilot_live_outcomes import _OPEN, _REVIEW, _OrderBook, _WorkingAttempt, _identity
from .v2_pilot_smoke import SMOKE_REVIEW, buy_smoke, claim_smoke, smoke_key, smoke_pending, working_smoke
from .v2_pilot_status import PermitDisabled, session_state, verify_permit
from .v2_pilot_storage import claim_opportunity
from .v2_pilot_trade_evidence import TradeEvidence, full_evidence, read_fuse
from .v2_pilot_settlement import _grant_gate, _lock_reasons, _reconcile_pilot_orders, _release_refused
from .v2_pilot_market import PLACEMENT_CLOSED, PilotMarketDecision, read_pilot_market
from .v2_pilot_quotes import live_batch
from .v2_pilot_rehearsal import (
    PaperApproval, PaperIdentity, PilotCycleEvidence, PilotCycleResult, PilotOrderResult, PilotReconciliation,
)
from .v2_pilot_run_lease import PilotJournalStore, PilotSession, PilotStore, _PilotSettlementStore
from .v2_pilot_runtime import (
    PilotPlan as PilotPlan, PilotRuntime as PilotRuntime, _require, _require_pilot_mode, _require_pilot_service,
    _require_pilot_wiring, require_zero_order_day,
)
from .v2_pre_submit_guard import (
    PaperPositionSnapshot, StrictPilotWiring, V2PreSubmitBlocked, V2PreSubmitGuardConfig,
    V2PreSubmitGuardedExecutionPort,
)


# ib_insync starts orders PendingSubmit. Classes follow QPK's account journal.
_UNCONFIRMED = ("PendingSubmit", "ApiPending", "ApiPendingSubmit")
_WORKING = ("Submitted", "PreSubmitted", "Partial", "PartiallyFilled")
_REFUSED = ("Rejected", "rejected", "Cancelled", "ApiCancelled")
_MAX_ACK_TIMEOUT_SECONDS = 30.0


def build_pilot_cycle(
    runtime: PilotRuntime, *, run_lease: Lease | None = None, trade: TradeEvidence | None = None,
) -> _SettlementCycle:
    """Without an entry lease the cycle can only be inspected, never executed."""
    cycle = verified_cycle(runtime, run_lease, trade=trade)
    try:
        cycle.batch = cycle.control()
    except (PilotControlRejected, OSError) as exc:
        if run_lease is None or not runtime.settle_only:
            raise
        disabled = isinstance(exc, PermitDisabled) or getattr(exc, "reason", None) == "PILOT_STOP_ACTIVE"
        cycle.trade.decision.settle_only = {cycle.control_source: "off" if disabled else "unavailable"}
        return _SettlementCycle(runtime, cycle.config, run_lease, cycle.trade)
    if run_lease is None:
        cycle.read_fuse()
    return cycle


def verified_cycle(
    runtime: PilotRuntime, run_lease: Lease | None, *, registration=False, capture_only=False,
    trade: TradeEvidence | None = None,
) -> _PilotCycle:
    r, ns, guard = runtime, runtime.namespace, runtime.guard
    _require_pilot_wiring(r, ns, guard)
    config = r.approved()
    (_require_pilot_service if registration else _require_pilot_mode)(r, ns, guard, config)
    _require(config.account_id == ns.account_id == guard.account_id)
    _require(ns.execution_marker.startswith("gs://") and bool(ns.execution_marker[5:].split("/")[0])
             and ns.capital_state != ns.execution_marker)
    cycle = _PilotCycle(r, config, run_lease, trade or TradeEvidence.start(runtime))
    cycle.read_identity(capture_only=capture_only)
    return cycle


class _SettlementCycle:
    """Account observation and settlement without a planner, cancellation path or execution port."""
    fuse: PilotFuseEvidence

    def __init__(self, runtime: PilotRuntime, config: PilotRuntimeConfig, run_lease: Lease | None, trade: TradeEvidence):
        self.run_lease, self.trade = run_lease, trade
        self.r, self.config, self.limits = runtime, config, config.limits
        trade.decision.cap_digest = self.limits.cap_record.digest
        self.day = trade.day = runtime.now().astimezone(_ET).date()
        self.release_id = submission_release_digest(runtime.release)
        self.store = PilotJournalStore(local_dir=None, cloud_prefix_uri=runtime.namespace.execution_marker)
        self.settlement = _PilotSettlementStore(self.store, account_id=config.account_id, profile=runtime.binding.strategy_id)
        self.cap = PilotStore(runtime.namespace.capital_state)
        self.reconciliation = PilotReconciliation()
        self.checked_at: datetime | None = None
        self.submitted = 0
        self.cancel_attempted = False
        self.child_alerts: set[str] = set()

    def read_identity(self, *, capture_only: bool = False) -> PaperIdentity:
        return self.r.verified_identity(self.config, capture_only=capture_only)

    def read_fuse(self):
        r = self.r
        _require(r.fuse.uri == self.limits.fuse_source and r.fuse.calendar_version == self.limits.calendar_version
                 and r.fuse.max_fuse_age_seconds <= self.limits.max_fuse_age_seconds)
        r.fuse.session_state = session_state(self.day, self.limits.calendar_version)
        return read_fuse(self)

    def snapshot(self) -> PilotSnapshot:
        """One standalone observation, including any commission retries."""
        self.report = self.r.read_flex()
        with ExitStack() as self.quotes:
            self.read_quote = self.quotes.enter_context(self.r.open_quotes(self.limits))
            return self._snapshot()

    def _recapture(self, live: tuple[str, ...] = (), delay: float | None = None) -> None:
        self.quotes.close()
        if delay is not None:
            self.r.sleep(delay)
        self.read_quote = self.quotes.enter_context(self.r.open_quotes(self.limits, live))

    def _snapshot(self) -> PilotSnapshot:
        r = self.r
        return read_with_commission_wait(
            self._snapshot_once, lambda seen: self.risk.hold_pilot_observation(facts=seen.risk),
            lambda seconds: self._recapture(delay=seconds),
            r.commission_reads, r.commission_wait_seconds,
        )

    def _before_sample(self, market: PilotMarketDecision):
        assert market.sample_check is not None
        if reason := market.sample_check(self.r.now()):
            raise SessionGuardRejected(reason)
        self.trade.observation_pending = True
        return self.risk.begin_sample(self.day) if self.limits.books else None

    def _snapshot_once(self) -> PilotSnapshot:
        r = self.r
        self.read_identity()
        market = read_pilot_market(r.ib, limits=self.limits, read_quote=self.read_quote, utc_now=r.now,
                                   monotonic=r.monotonic, checks=self.trade.checks)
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
            flex_report=self.report, order_keys=self.book.keys, now=r.now(),
            before_sample=lambda: self._before_sample(market),
        )
        if self.limits.books and snapshot.risk.loss.reconciled:
            signal, _ = load_signal(r.namespace.signal_state, r.registration_sha256, self.limits.risk_tier)
            _require(signal.trade_date == self.day, "PILOT_SIGNAL_CHANGED")
            snapshot = sized(snapshot, self.limits, signal.funds)
        if keys is None:
            return replace(snapshot, risk=replace(snapshot.risk, exposure=replace(snapshot.risk.exposure, reconciled=False)))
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
            session=session, limits=self.config.limits, load_record=lambda: r.read_document("pilot-live-cap.v1"),
            state_store=self.cap, max_observation_gap=r.max_observation_gap, now=r.now,
            initialized_store=PilotStore(r.namespace.capital_state + ".initialized", session),
        )
        guard.trade, guard.settlement = self.trade, self.settlement
        self.trade.intent_id = intent_id
        return guard

    def _observe(self) -> str | None:
        try:
            self.current = self._snapshot()
        except SessionGuardRejected as exc:
            if exc.reason == "PILOT_FACTS_INCOMPLETE" and self.trade.unresolved:
                raise PilotCapRejected(exc.reason, _REVIEW) from exc
            raise
        except Exception as exc:
            if not self.trade.observation_pending:
                raise SessionGuardRejected("PILOT_FACTS_INCOMPLETE") from exc
            self.risk.record_observation_gap()
            raise PilotCapRejected("PILOT_FACTS_INCOMPLETE", _REVIEW) from exc
        self.reconciliation = self.trade.reconciliation = PilotReconciliation(orders="unresolved", fills="unresolved")
        self.reconciliation, filled_intent = _reconcile_pilot_orders(
            self.risk, self.current.risk, self.r._working, self.book, self.trade,
        )
        self.trade.reconciliation = self.reconciliation
        return filled_intent

    def _start(self, signal_date: date) -> PilotCycleResult:
        r = self.r
        _require(type(signal_date) is date and signal_date <= self.day, "INVALID_SIGNAL_DATE")
        # Observation uses the account journal without creating an order intent or grant.
        self.risk = self._guard(submission_binding_digest({"observe": r.approval_id, "day": self.day.isoformat()}))
        if self.limits.trend and getattr(getattr(r.plan, "__self__", None), "trend_off", False):
            self.risk.sync_trend(self.risk.read_state())
        try:
            self.report = r.read_flex()
        except Exception:
            return self.trade.blocked(("PILOT_FLEX_UNAVAILABLE",))
        result = prepare_day(replace(r, read_flex=lambda *span: r.read_flex(*span) if span else self.report), self.config, self.risk, self.day)
        if self.limits.books:
            self.limits = self.risk.active_limits(self.risk.read_state())
        if result:
            return result
        result = None
        try:
            with ExitStack() as self.quotes:
                self.read_quote = self.quotes.enter_context(r.open_quotes(self.limits))
                result = self._execute(signal_date)
        except Exception:
            if self.cancel_attempted:
                return PilotCycleResult("unknown", (_REVIEW,), self.trade.evidence((_REVIEW,), interrupted=True))
            # A disconnect can also break cancellation after an unknown submission.
            if result is None or result.status != "unknown":
                raise
        return result

    def _execute(self, signal_date: date) -> PilotCycleResult:
        self._observe()
        _require(self.reconciliation.fills != "unresolved" and self.reconciliation.orders != "unresolved", _REVIEW)
        return PilotCycleResult("completed", (), self._evidence(()))

    def _evidence(self, alerts: tuple[str, ...], *, interrupted=False) -> PilotCycleEvidence:
        return full_evidence(self, alerts, interrupted=interrupted)

    def run(self, *, signal_date: date, approval: PaperApproval, guard: V2PreSubmitGuardConfig) -> PilotCycleResult:
        _require(guard == self.r.guard and approval == self.r.paper_approval)
        return self.execute(signal_date)

    def execute(self, signal_date: date) -> PilotCycleResult:
        try:
            result = self._start(signal_date)
        except PilotLimitError as exc:
            result = self.trade.blocked((exc.code,))
        except PilotCapRejected as exc:
            try:
                record = self._evidence if self.reconciliation.orders == "unresolved" else self.trade.evidence
                evidence = record(exc.reasons, interrupted=True)
            except PilotCapRejected as unavailable:
                result = self.trade.blocked(tuple(dict.fromkeys((*exc.reasons, *unavailable.reasons))))
            else:
                result = PilotCycleResult("blocked", exc.reasons, evidence)
        except AccountSubmissionError:
            status = "unknown" if self.submitted else "blocked"
            reasons = ("PILOT_WRITER_AUTHORITY_UNAVAILABLE",)
            result = PilotCycleResult(status, reasons, self.trade.evidence(reasons, interrupted=True))
        except V2PreSubmitBlocked as exc:
            result = self.trade.blocked(exc.reason_codes)
        except (PilotControlRejected, PilotFuseRejected, SessionGuardRejected) as exc:
            result = self.trade.blocked((exc.reason,))
        if self.submitted > 0 and result.status == "blocked":
            return replace(result, status="unknown", reasons=(*result.reasons, _REVIEW))
        if result.status == "completed" and self.trade.decision.settle_only:
            return replace(result, reasons=("PILOT_SETTLE_ONLY",))
        return result


class _PilotCycle(_SettlementCycle):
    permit: PilotControlPermit
    scaling: CapitalScalingDecision
    read_scaling: Callable[[], CapitalScalingDecision]
    batch: PilotControlPermit | None = None
    object_batch: PilotControlPermit | None = None
    smoke_order: OrderIntent | None = None

    def _start(self, signal_date: date) -> PilotCycleResult:
        _require(self.batch is not None)
        return super()._start(signal_date)

    def control(self) -> PilotControlPermit:
        r, batch = self.r, self.object_batch
        console = None
        if r.control_env is not None:
            self.control_source = "runtime"
            console = require_pilot_runtime_control(
                platform="ibkr", account=r.binding.account_key, expected_target_id=r.target_id,
                expected_profile=r.binding.strategy_id, expected_risk_tier=r.risk_tier,
                env=r.control_env, batch=self.batch, now=r.now(),
            )
            if not isinstance(console, PilotControlPermit):
                raise PilotControlRejected()
        self.control_source = "permit"
        permit = verify_permit(r, batch, console, self.trade.checks)
        if batch is None:
            self.object_batch = permit
        return console or permit

    def _intent(self, signal_date: date, targets: Mapping[str, Decimal]) -> str:
        metadata = dict(signal_date=signal_date.isoformat(), trade_date=self.day.isoformat(),
                        allocation={symbol: str(weight) for symbol, weight in targets.items()})
        return submission_intent_digest(metadata, self.r.binding.strategy_id)

    @staticmethod
    def _smoke_intent(intent_id: str) -> str:
        return submission_binding_digest({"intent_id": intent_id, "pilot_smoke": True})

    def _wire(self, signal_date: date, plan: PilotPlan, *, smoke: bool) -> None:
        r = self.r
        self.weights = dict(plan.targets)
        intent_id = self._intent(signal_date, plan.targets)
        if smoke:
            intent_id = self._smoke_intent(intent_id)
        self.risk = self._guard(intent_id)
        self.session_port = SessionGuardedExecutionPort(self, now=r.now)
        self.port = V2PreSubmitGuardedExecutionPort(
            self.session_port, r.guard, r.read_halt, r.read_heartbeats, self.read_scaling,
            load_paper_positions=lambda: PaperPositionSnapshot(
                self.current.risk.account.observed_at, self.current.risk.account.sellable,
            ),
            now=r.now, strict_pilot=StrictPilotWiring(self.risk, lambda _: self.current.risk),
        )

    def _marker_prefix(self, signal_date: date) -> str:
        return build_execution_marker_key(
            platform="ibkr", strategy_profile=self.r.binding.strategy_id, account_scope=self.config.account_id,
            execution_mode="live" if self.r.guard.mode == "pilot_live" else "paper",
            signal_date=signal_date, effective_date=self.day,
        )

    def _claim_owner(self) -> None:
        session = self.risk.session
        session.require_writer_authority()
        owner = claim_account_owner(
            self.store, broker="ibkr", account_id=self.config.account_id, owner_id=self.r.binding.strategy_id,
        )
        _require(owner.allowed, "PILOT_EXECUTION_CLAIM_DENIED")

    def _claim(self, signal_date: date, key: str, order: OrderIntent) -> None:
        session = self.risk.session
        session.require_writer_authority()
        if self.smoke_order is not None:
            claim = claim_smoke(session, self.smoke_order, signal_date, self.day, self.r.now())
            seq = order.metadata["pilot_smoke_seq"]
            created = claim_opportunity(self.store, smoke_key(f"{key}/smoke", seq), {**claim, "pilot_smoke_seq": seq})
        else:
            seq = self.child.seq
            metadata: dict[str, object] = dict(
                quantity=order.quantity, limit_price=order.limit_price, intent_id=session.intent_id,
            )
            if seq == 1:
                metadata.update(side=order.side, total=self.child.remaining)
            created = claim_opportunity(self.store, f"{key}/{seq}", metadata)
            if created and seq == MAX_CHILDREN:
                self.child_alerts.add(CHILD_LIMIT)
        _require(created, "PILOT_EXECUTION_CLAIM_DENIED")

    def _final(self, order: OrderIntent) -> None:
        final_check(self, order)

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
        return submit_reserved(self, order)

    def _cancel_open(self, signal_date: date) -> PilotCycleResult | None:
        state = self.risk.read_state()
        if len(state.pending) != 1 or blocking(_lock_reasons(state), True):
            return None
        [item] = state.pending
        aid, order = item.attempt_id, item.order
        if aid is None or order.trade_date != self.day:
            return None
        request = self.settlement._read(aid, CANCEL_REQUEST)
        if request is not None:
            if self.r.control_env is not None:
                outcome = self.settlement._read(aid, CANCEL_OUTCOME)
                if outcome and outcome.get("outcome") == "not_sent":
                    return self.trade.blocked((_REVIEW,))
            return self._cancel_pending(request)
        if not self._cancel_now(order, state):
            ack = self.settlement._read(aid, "pilot_ack")
            if not ack or not ack.get("acknowledged_at"):
                return None
            if self.r.now() - datetime.fromisoformat(ack["acknowledged_at"]) <= timedelta(seconds=300):
                return None
        key = f"{self._marker_prefix(signal_date)}/{order.symbol}"
        if not (ordinary_child(self.risk.session, key, item) or working_smoke(self.risk.session, key, item, state.history)):
            return None
        return self._cancel_working(item, key)

    def _cancel_now(self, order, state):
        if self.market.placement_closed(self.r.now()):
            return True
        if order.side == "buy" and order.symbol == "DBMF" and sleeve(state).get("trend_ended"):
            return True
        return bool(state.history and order.side == "buy" and (
            state.daily_latched_at or state.max_loss_latched_at or self.fuse.reductions_only
            or self.r.now() >= self.limits.cap_record.valid_until))

    def _cancel_working(self, item, key: str) -> PilotCycleResult | None:
        aid, order = item.attempt_id, item.order
        for trade in self.book.open_trades:
            perm, client, number, ref = _identity(trade.order)
            if (trade.order.account == self.config.account_id and client == self.r.ib.client.clientId
                    and ref == aid and self.book.keys.get((perm, client, number)) == order.order_key
                    and trade.orderStatus.status in _WORKING and trade.orderStatus.remaining > 0):
                return self._request_cancel(trade.order, aid, order.symbol, key)
        return None

    def _check_cancel_stops(self) -> None:
        check_cancel_stops(self)

    def _cancel_pending(self, request) -> PilotCycleResult:
        alerts = () if request.get("end_of_day") else ("PILOT_REQUOTE_PENDING",)
        return PilotCycleResult("completed", (), self._evidence(alerts))

    def _request_cancel(self, order, aid: str, symbol: str, key: str) -> PilotCycleResult:
        request: dict[str, object] = {"symbol": symbol, "trade_date": self.day.isoformat()}
        if (not self.market.placement_closed(self.r.now())
                and sum(row[CANCEL_REQUEST] == request for row in self.settlement.records()) >= 3):
            self.risk.session.require_writer_authority()
            self.store.claim_marker(f"{key}/requote-limit")
            reasons = ("PILOT_REQUOTE_LIMIT",)
            return PilotCycleResult("blocked", reasons, self._evidence(reasons))
        self._check_cancel_stops()
        now, close = self.r.now(), self.market.market_close
        assert close is not None
        _require(now < close, "FUSE_SESSION_BLOCKED")
        if self.market.placement_closed(now):
            request["end_of_day"] = True
        if self.settlement._create(aid, CANCEL_REQUEST, request) is True:
            final_cancel(self, aid, close)
            self.cancel_attempted = True
            self.trade.cancel_calls += 1
            if self.r.ib.cancelOrder(order) is None:
                return PilotCycleResult("unknown", (_REVIEW,), self.trade.evidence((_REVIEW,), interrupted=True))
            if self.r.control_env is not None:
                self.settlement._create(aid, CANCEL_OUTCOME, {"outcome": "sent"})
        return self._cancel_pending(request)

    def _execute(self, signal_date: date) -> PilotCycleResult:
        filled_intent = self._observe()
        self.fuse = self.read_fuse()
        if self.reconciliation.orders == "open":
            if result := self._cancel_open(signal_date):
                return result
            _require(self.reconciliation.fills != "unresolved", _REVIEW)
        settled = self.reconciliation.orders == "settled"
        if settled and filled_intent is None:
            return PilotCycleResult("completed", (), self._evidence(()))
        pending = self._smoke_pending() if self.reconciliation.orders == "matched" else None
        self.planning = PilotPlanning(self, signal_date)
        plan = self.planning.plan()
        self.trade.planned = 0
        if not plan.orders or plan.reason_codes or not plan.rebalance:
            if settled:
                return PilotCycleResult("completed", (), self._evidence(()))
            return self._select(signal_date, plan, pending, ())

        live = live_batch(self.limits, plan.orders[0].symbol, self.current.risk.exposure.holdings)
        self.planning.prefetch(plan)
        if settled and not self.limits.books:
            pending = self._smoke_pending()
        self._recapture(live)
        self.current = self._snapshot_once()
        self.risk.hold_pilot_observation(facts=self.current.risk)
        _require(not self.current.unreported, "PILOT_FACTS_INCOMPLETE")
        plan = self.planning.plan()
        if settled:
            intent = self._intent(signal_date, plan.targets)
            if not plan.targets or filled_intent not in (intent, self._smoke_intent(intent)):
                return PilotCycleResult("completed", (), self._evidence(()))
            self.reconciliation = self.trade.reconciliation = replace(self.reconciliation, orders="matched")
        return self._select(signal_date, plan, pending, live)

    def _smoke_pending(self):
        return None if self.limits.books else smoke_pending(self.risk.session)

    def _select(
        self, signal_date: date, plan: PilotPlan, pending: int | None, live: tuple[str, ...],
    ) -> PilotCycleResult:
        r, prefix = self.r, self.planning.prefix
        if plan.reason_codes:
            return PilotCycleResult("blocked", plan.reason_codes, self._evidence(plan.reason_codes))
        if not plan.rebalance:
            require_zero_order_day(r, plan, self.reconciliation)
            return PilotCycleResult("completed", (), self._evidence(()))
        _require(plan.mandatory or self.scaling.lambda_eff is not None, "OD12_NO_NEW_RISK")
        self.trade.planned = len(plan.orders)
        targets = evaluate_pilot_targets(
            targets=plan.targets, frozen_targets=plan.frozen_targets, is_valid=plan.is_valid,
            reason_codes=plan.reason_codes, target_id=r.target_id, risk_tier=self.limits.risk_tier,
            limits=self.limits, now=r.now(), zero_risk=plan.mandatory,
        )
        if not targets.allowed:
            raise PilotCapRejected(*targets.reasons)
        if self.limits.books:
            pending = buy_smoke(self.risk, self.day, plan)
        self.mandatory = plan.mandatory
        self._wire(signal_date, plan, smoke=bool(pending and plan.orders))
        # A day-wide claim from a pre-v3 revision means this day already executed under the old rule.
        _require(not self.store.has_marker(prefix), "PILOT_EXECUTION_CLAIM_DENIED")
        selected = self.planning.first(plan, self.risk.read_state(), bound=False)
        if selected is None:
            _require(self.reconciliation.orders != "unresolved", _REVIEW)
            return PilotCycleResult("completed", (), self._evidence(()))
        order, self.child = selected
        _require(order.symbol in self.limits.allowed_symbols, "PILOT_SYMBOL_NOT_ALLOWED")
        _require(order.side == "sell" or not self.fuse.reductions_only, "FUSE_LEVEL_BLOCKED")
        _require(order.symbol in live, "PILOT_QUOTE_CHANGED")
        if pending:
            _require(order.side == "buy", SMOKE_REVIEW)
            order = replace(order, quantity=1, metadata={**order.metadata, "pilot_smoke": True, "pilot_smoke_seq": pending})
            self.smoke_order = order
        else:
            order = replace(order, metadata={**order.metadata, "pilot_child_seq": self.child.seq})
        order = prepare_order(self, order)
        if self.market.placement_closed(r.now()):
            return PilotCycleResult("completed", (), self._evidence((PLACEMENT_CLOSED,)))
        self.planning.freeze(plan, order)
        self._claim_owner()
        self.risk.claim_opportunity = lambda: self._claim(signal_date, f"{prefix}/{order.symbol}", order)
        return self._dispatch(order) or PilotCycleResult("completed", (), self._evidence(()))

    def _dispatch(self, order: OrderIntent) -> PilotCycleResult | None:
        """Submit one order; return a blocking result for a refusal or unknown outcome, else None."""
        # The only grant request of the pilot cycle (inside port.submit_order) sits behind this gate.
        _grant_gate(
            self.risk, released=self.reconciliation.orders == "settled", orders=self.reconciliation.orders,
            order=order, facts=self.current.risk,
        )
        self.risk.admitting = True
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
            self.r._working[grant.attempt_id] = _WorkingAttempt(self.risk.session, grant)
        elif status in _REFUSED:
            # Journal is TERMINAL: keep the true status and stop; the next observation settles it.
            return self._failed_order(status, ("PILOT_BROKER_ORDER_TERMINAL",))
        elif status != "Filled":
            return self._failed_order("Unknown", (_REVIEW,))
        self._record(status)
        return None

    def _refused(self, exc: SessionGuardRejected) -> PilotCycleResult:
        reasons = exc.__cause__.reasons if isinstance(exc.__cause__, PilotCapRejected) else (exc.reason,)
        if isinstance(exc.__cause__, AccountSubmissionError):
            # A definite non-submission does not grant authority to settle it.
            self.risk.session.require_writer_authority()
        if self.trade.observation_pending:
            return self._failed_order("Rejected", reasons)
        grant = self.risk.grant
        try:
            evidence = PilotOrderEvidence(grant.attempt_id, None, f"{grant.intent_id}/{grant.order_sha256}")
            _release_refused(self.risk, self.current.risk, self.risk.reservation_id, evidence)
        except PilotCapRejected as refusal:
            reasons = tuple(dict.fromkeys((*reasons, *refusal.reasons)))
        return self._failed_order("Rejected", reasons)

    def _failed_order(self, outcome: str, reasons: tuple[str, ...]) -> PilotCycleResult:
        try:
            self._record(outcome)
            evidence = self._evidence(reasons, interrupted=True)
        except PilotCapRejected as exc:
            reasons = tuple(dict.fromkeys((*reasons, *exc.reasons)))
            evidence = self.trade.evidence(reasons, interrupted=True)
        return PilotCycleResult("unknown" if outcome == "Unknown" else "blocked", reasons, evidence)

    def _record(self, status: str) -> None:
        self.trade.decision.outcome = status
        try:
            version = self.cap.load()[1]
        except Exception as exc:
            self.trade.unresolved = None
            raise PilotCapRejected("STATE_UNAVAILABLE") from exc
        self.trade.orders.append(PilotOrderResult(
            (("risk", "rejected" if status == "Rejected" else "allowed"),),
            str(version), self.risk.reservation_id, self.risk.grant.attempt_id,
            str(self.permit.stop_revision) if self.checked_at else None, self.checked_at, status,
        ))
