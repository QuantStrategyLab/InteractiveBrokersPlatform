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
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common.execution_state import (
    AccountSubmissionGrant, AccountSubmissionSession, ExecutionMarkerStore,
    build_execution_marker_key, claim_account_owner, submission_binding_digest, submission_intent_digest,
    submission_release_digest,
)
from quant_platform_kit.common.models import ExecutionReport, OrderIntent
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_reservations import (
    PilotFill, PilotOrderEvidence, PilotOrderReservation, PilotRecovery, PilotReservationGuard, PilotRiskFacts,
    PilotUnknownResolution,
)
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


# QPK allows later observations only through the original session and consumed
# grant. Losing this reference on restart never authorizes a replacement grant.
@dataclass
class _WorkingAttempt:
    session: AccountSubmissionSession
    grant: AccountSubmissionGrant
    acknowledged_ids: frozenset[str]
    derived_total: tuple[Decimal, Decimal, Decimal] | None = None

    def gross(self, quantity: Decimal, price: Decimal) -> Decimal:
        # Only a locally calculated average can lose precision on the journal's
        # float round trip. Never substitute a snapshot for a broker price.
        if self.derived_total is not None:
            shares, average, total = self.derived_total
            if shares == quantity and average == price:
                return total
        return quantity * price


_WorkingAttempts = dict[str, _WorkingAttempt]
_REVIEW = "PILOT_RECONCILIATION_REQUIRED"


def _advance_working(
    item: PilotOrderReservation, facts: PilotRiskFacts, prior: dict, owners: _WorkingAttempts,
    persisted: tuple[PilotFill, ...],
) -> None:
    order = item.order
    owner = owners.get(prior["attempt_id"])
    if not facts.exposure.reconciled or not facts.loss.reconciled:
        return
    previous = exact_decimal(prior["filled_quantity"], "filled")
    if owner is None:
        if previous and item.working is None:
            raise PilotCapRejected(_REVIEW)
        return
    fills = {f.execution_id: f for f in facts.fills if f.order_key == order.order_key}
    filled = sum((f.quantity for f in fills.values()), Decimal(0))
    # Never replace the journal's price with the amount being checked for
    # the same shares. QPK retains the larger gross on a discrepancy.
    if filled < previous or filled > order.quantity:
        return
    if previous:
        history = {f.execution_id: f for f in persisted if f.order_key == order.order_key}
        if any(fills.get(eid) != old for eid, old in history.items()):
            raise PilotCapRejected(_REVIEW)
        # QPK retains disputed fills for turnover. Until it accepts a working
        # order, only the original acknowledgement identifies the partial fill.
        ids = owner.acknowledged_ids if item.working is None else history.keys()
        if not ids <= fills.keys():
            raise PilotCapRejected(_REVIEW)
        quantity = sum((fills[eid].quantity for eid in ids), Decimal(0))
        gross = sum((fills[eid].notional_usd for eid in ids), Decimal(0))
        price = exact_decimal(prior["observation"]["average_fill_price"], "price")
        if quantity != previous or gross != owner.gross(previous, price):
            raise PilotCapRejected(_REVIEW)
    if filled == previous and filled < order.quantity:
        return
    remaining = next((o for o in facts.exposure.working if o.order_key == order.order_key), None)
    if filled == order.quantity:
        if remaining is not None:
            return
        status = "Filled"
    elif (remaining is not None and remaining.quantity + filled == order.quantity
          and (remaining.symbol, remaining.side, remaining.limit_price) == (order.symbol, order.side, order.limit_price)):
        status = "PartiallyFilled"
    else:
        return
    gross = sum((f.notional_usd for f in fills.values()), Decimal(0))
    average = float(gross / filled)
    owner.session.require_writer_authority()
    owner.session.record_observation(owner.grant, ExecutionReport(
        order.symbol, order.side, float(order.quantity), status, float(filled), average,
        prior["observation"]["broker_order_id"],
    ))
    price = exact_decimal(average, "price")
    owner.derived_total = (filled, price, gross) if price * filled != gross else None


def _identity(row: Any) -> tuple[int, int, int, str]:
    return (getattr(row, "permId", 0), getattr(row, "clientId", 0),
            getattr(row, "orderId", 0), getattr(row, "orderRef", ""))


@dataclass
class _OrderBook:
    """Retain native identities from both snapshot reads before QPK normalization."""
    ib: Any
    keys: OrderKeys
    settlement: SettlementStore
    active: set[tuple[int, int, int, str]] = field(default_factory=set)
    executions: set[tuple[str, tuple[int, int, int, str], str, str]] = field(default_factory=set)

    def __getattr__(self, name):
        return getattr(self.ib, name)

    def __setattr__(self, name, value):
        if name in ("RequestTimeout", "RaiseRequestErrors"):
            setattr(self.ib, name, value)
        else:
            super().__setattr__(name, value)

    def _open(self, trades):
        for trade in trades:
            self.active.update((_identity(trade.order), _identity(trade.orderStatus)))
        return trades

    def reqAllOpenOrders(self):
        return self._open(self.ib.reqAllOpenOrders())

    def openTrades(self):
        return self._open(self.ib.openTrades())

    def reqExecutions(self, request):
        rows = self.ib.reqExecutions(request)
        for row in rows:
            ex = row.execution
            self.executions.add((ex.execId, _identity(ex), row.contract.symbol, ex.side))
        return rows

    def known_evidence(self, attempt_id, broker_id, item, facts, attempt):
        if broker_id and attempt["certainty"] == "TERMINAL":
            if _verified_identity(self, facts, attempt_id, item, attempt) is None:
                raise PilotCapRejected(_REVIEW)
        return PilotOrderEvidence(attempt_id, broker_id, item.order.order_key)


def _related(identity, expected):
    p, c, n, ref = identity
    perm, client, number, attempt_id = expected
    return p == perm or (c, n) == (client, number) or ref == attempt_id


def _consistent(identity, expected):
    p, c, n, ref = identity
    perm, client, number, attempt_id = expected
    return (p in (0, perm) and (c, n) in ((0, 0), (client, 0), (client, number))
            and ref in ("", attempt_id))


def _verified_identity(
    book: _OrderBook, facts: PilotRiskFacts, attempt_id: str, item: PilotOrderReservation, attempt: dict,
) -> tuple[int, int, int, str] | None:
    """Require the submission, first receipt and native fills to identify one order."""
    keys, store = book.keys, book.settlement
    account = facts.exposure.account_id
    order = item.order
    identities = [identity for identity, key in keys.items() if key == order.order_key]
    if len(identities) != 1:
        return None
    perm, client, number = identities[0]
    if perm <= 0 or client < 0 or number <= 0 or any(
        other != identities[0] and (other[0] == perm or other[1:] == (client, number)) for other in keys
    ):
        return None

    expected = (perm, client, number, attempt_id)
    broker_id = f"{client}:{number}"
    pending = store._read(attempt_id, "pending")
    broker = store._read(attempt_id, "broker")
    permanent = store._read(attempt_id, "permanent")
    ids = {f.execution_id for f in facts.fills if f.order_key == order.order_key}
    ack = store._read(attempt_id, "pilot_ack")
    if (not pending or pending["attempt_id"] != attempt_id or pending["client_id"] != client
            or (pending["symbol"], pending["side"], pending["quantity"]) != (order.symbol, order.side, order.quantity)
            or store._read(attempt_id, "not_submitted") is not None
            or (broker is not None and broker["order_id"] != str(number))
            or (permanent is not None and permanent["permanent_id"] != perm)
            or attempt["observation"]["broker_order_id"] not in (None, broker_id)
            or not ack or not set(ack["execution_ids"]) <= ids
            or ack["account"] != account or ack["order_ref"] != attempt_id
            or not all(_consistent(identity, expected) for identity in ack["identities"])
            or any(_related(identity, expected) for identity in book.active)):
        return None

    for eid, identity, symbol, side in book.executions:
        if _related(identity, expected) or eid in ids:
            if (identity != expected or eid not in ids
                    or symbol != order.symbol or side != ("BOT" if order.side == "buy" else "SLD")):
                return None
    return expected


def _unknown_resolution(
    book: _OrderBook, facts: PilotRiskFacts, attempt_id: str, item: PilotOrderReservation, attempt: dict,
) -> PilotUnknownResolution | None:
    expected = _verified_identity(book, facts, attempt_id, item, attempt)
    if expected is None:
        return None
    perm, client, number, _ = expected
    broker_id = f"{client}:{number}"
    ib, account, order = book.ib, facts.exposure.account_id, item.order

    # A local Trade can still hold the reference we sent. Require the broker
    # to echo it on a unique completed order, including after a timeout.
    def matches(trade):
        return _related(_identity(trade.order), expected) or _related(_identity(trade.orderStatus), expected)

    previous = ib.RaiseRequestErrors
    try:
        ib.RaiseRequestErrors = True
        completed = [t for t in ib.reqCompletedOrders(apiOnly=False) if matches(t)]
    finally:
        ib.RaiseRequestErrors = previous
    if len(completed) != 1:
        return None
    trade = completed[0]
    terminal, contract, status = trade.order, trade.contract, trade.orderStatus.status
    if (terminal.account != account or terminal.permId != perm or terminal.orderRef != attempt_id
            or not _consistent(_identity(terminal), expected) or not _consistent(_identity(trade.orderStatus), expected)
            or (contract.symbol, contract.secType, contract.currency) != (order.symbol, "STK", "USD")
            or terminal.action.lower() != order.side or terminal.totalQuantity != order.quantity
            or terminal.orderType != "LMT" or exact_decimal(terminal.lmtPrice, "limit") != order.limit_price
            or status not in ("Filled", "Cancelled", "ApiCancelled", "Rejected", "rejected")):
        return None
    # ib_insync gives completed orders a default zero OrderStatus. Take the
    # explicit quantity and use only an independent orderStatus average.
    filled = exact_decimal(terminal.filledQuantity, "filled")
    callbacks = [t for t in ib.trades() if matches(t) and t is not trade]
    gross = Decimal(0)
    if filled or callbacks:
        if len(callbacks) != 1:
            return None
        callback = callbacks[0].orderStatus
        if (callbacks[0].order.account != account or not _consistent(_identity(callbacks[0].order), expected)
                or (callback.permId, callback.clientId, callback.orderId) != (perm, client, number)
                or callback.status != status or callback.filled != filled
                or (status == "Filled" and callback.remaining != 0)):
            return None
        gross = filled * exact_decimal(callback.avgFillPrice, "price")
    return PilotUnknownResolution(account, attempt_id, broker_id, status, filled, gross, terminal.orderRef)


def _observe_unknown(
    guard: PilotReservationGuard, facts: PilotRiskFacts, unknown: dict[str, PilotOrderReservation],
    book: _OrderBook, attempts: dict,
) -> None:
    resolution = None
    try:
        for attempt_id, item in unknown.items():
            resolution = _unknown_resolution(book, facts, attempt_id, item, attempts[attempt_id])
            if resolution is not None:
                break
    except Exception:
        # A missing terminal must not suppress provisional fills or loss latches.
        resolution = None
    decision = guard.observe_pilot_risk(facts=facts, resolution=resolution)
    if decision.reasons:
        raise PilotCapRejected(*decision.reasons)


def _reconcile_pilot_orders(
    guard: PilotReservationGuard, facts: PilotRiskFacts, owners: _WorkingAttempts, book: _OrderBook,
) -> PilotReconciliation:
    keys = book.keys
    try:
        state = guard.read_state()
        bound = {p.attempt_id: p for p in state.pending if p.attempt_id is not None}
        attempts = guard.session.read_state()["attempts"] if bound else {}
        outcomes = {}
        unknown = {}
        for attempt_id, item in bound.items():
            attempt = attempts.get(attempt_id, {})
            observation = attempt.get("observation")
            broker_id = observation and observation["broker_order_id"]
            key = item.order.order_key
            if attempt.get("certainty") == "UNKNOWN" or "pilot_resolution" in attempt:
                unknown[attempt_id] = item
            else:
                outcomes[attempt_id] = book.known_evidence(attempt_id, broker_id, item, facts, attempt)
            # A missing receipt ID does not invalidate the trusted mapping
            # for provisional fills. It cannot by itself settle the order.
            if (broker_id or attempt_id not in unknown) and any(
                mapped == key and f"{client}:{number}" != broker_id for (_, client, number), mapped in keys.items()
            ):
                facts = replace(facts, exposure=replace(facts.exposure, reconciled=False))
        # QPK checks all quantities together, even when settling a single order.
        for attempt_id, item in bound.items():
            attempt = attempts.get(attempt_id)
            if attempt and attempt["certainty"] == "KNOWN_PENDING":
                _advance_working(item, facts, attempt, owners, state.fills)
    except Exception as exc:
        # Preserve QPK's loss observations even when the journal is unavailable.
        observation = guard.observe_pilot_risk(facts=facts)
        raise PilotCapRejected(*observation.reasons or (_REVIEW,)) from exc
    if bound:
        if unknown:
            _observe_unknown(guard, facts, unknown, book, attempts)
        for attempt_id, outcome in outcomes.items():
            guard.reconcile_submission(
                reservation_id=bound[attempt_id].reservation_id, facts=facts, outcome=outcome,
            )
        state = guard.read_state()
        for attempt_id in bound.keys() - {p.attempt_id for p in state.pending}:
            owners.pop(attempt_id, None)

    abandoned = [p for p in state.pending if p.attempt_id is None]
    if abandoned and len(abandoned) == len(state.pending) and all(
        p.created_at < facts.account.observed_at and p.order.order_key not in keys.values() for p in abandoned
    ) and facts.exposure.reconciled and not facts.exposure.working and facts.loss.reconciled:
        # The previous synchronous submit has ended. QPK rechecks writer
        # authority, exact reservation set, absence of grants and fills at CAS.
        decision = guard.recover(facts=facts, recovery=PilotRecovery(
            state.approval_id, state.trade_date, state.watermark,
            unsubmitted_reservation_ids=tuple(p.reservation_id for p in abandoned),
        ))
    elif not bound or abandoned:
        decision = guard.observe_pilot_risk(facts=facts)
    else:
        return PilotReconciliation(orders="matched", fills="matched")
    if decision.reasons:
        raise PilotCapRejected(*decision.reasons)
    if abandoned and decision.state.pending:
        return PilotReconciliation(orders="unresolved")
    return PilotReconciliation(orders="matched", fills="matched")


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
    _working: _WorkingAttempts = field(default_factory=dict, compare=False, repr=False)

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
    working: _WorkingAttempts

    def _merge(self, state, facts, fills, journal, reconciliation, amounts, bound_attempt):
        # QPK reconstructs gross from a float average. Supply the original
        # decimal total for those observations that cannot round-trip exactly.
        for item in state.pending:
            owner = self.working.get(item.attempt_id)
            key = item.order.order_key
            if owner and owner.derived_total and key in amounts:
                attempt = journal["attempts"][item.attempt_id]
                amounts[key] = owner.gross(
                    exact_decimal(attempt["filled_quantity"], "filled"),
                    exact_decimal(attempt["observation"]["average_fill_price"], "price"),
                )
        return super()._merge(state, facts, fills, journal, reconciliation, amounts, bound_attempt)

    def bind_submission(self, *, reservation_id: str, grant: AccountSubmissionGrant) -> None:
        super().bind_submission(reservation_id=reservation_id, grant=grant)
        self.grant, self.reservation_id = grant, reservation_id


def build_pilot_cycle(runtime: PilotRuntime) -> _PilotCycle:
    r, ns, guard = runtime, runtime.namespace, runtime.guard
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
    config = r.approved()
    if guard.mode == "pilot_live":
        _require(guard.pilot_live_enabled and r.control_env is not None and r.paper_permit is None)
    else:
        approval = r.paper_approval
        _require(guard.paper_enabled and r.control_env is None and callable(r.paper_permit)
                 and isinstance(approval, PaperApproval) and approval.service_name == guard.service_name
                 and approval.namespace == ns and approval.limits == config.limits
                 and r.live_namespace is not None and ns.isolated_from(r.live_namespace))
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
        self.settlement = SettlementStore(self.store, account_id=config.account_id, profile=runtime.binding.strategy_id)
        self.cap = GcsPilotCapStateStore(runtime.namespace.capital_state)
        self.batch: PilotControlPermit | None = None
        self.orders: list[PilotOrderResult] = []
        self.reconciliation = PilotReconciliation()
        self.checked_at: datetime | None = None
        self.planned = 0
        self.submitted = 0
        self.acknowledged_ids: frozenset[str] = frozenset()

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
        self.book = _OrderBook(r.ib, dict(r.read_order_keys()), self.settlement)
        return collect_pilot_facts(
            ib=self.book, config=self.config, baseline=r.baseline, quotes=market.quotes,
            flex_report=r.read_flex(), order_keys=self.book.keys, now=r.now(),
        )

    def _guard(self, intent_id: str) -> _BoundGuard:
        r, profile = self.r, self.r.binding.strategy_id
        session = AccountSubmissionSession(
            self.store, broker="ibkr", account_id=self.config.account_id, owner_id=profile, profile=profile,
            intent_id=intent_id, release_id=self.release_id, clock=r.now,
        )
        guard = _BoundGuard(
            session=session, limits=self.limits, load_record=lambda: r.read_document("pilot-live-cap.v1"),
            state_store=self.cap, max_observation_gap=r.max_observation_gap, now=r.now,
        )
        guard.working = r._working
        return guard

    def _observe(self) -> None:
        try:
            self.current = self.snapshot()
        except SessionGuardRejected:
            raise
        except Exception as exc:
            self.risk.record_observation_gap()
            raise PilotCapRejected("PILOT_FACTS_INCOMPLETE", _REVIEW) from exc
        self.reconciliation = PilotReconciliation(orders="unresolved", fills="unresolved")
        self.reconciliation = _reconcile_pilot_orders(
            self.risk, self.current.risk, self.r._working, self.book,
        )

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
        _require(self.reconciliation.orders == "matched", _REVIEW)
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

        def pre_place() -> None:
            try:
                self._final(order)
            except SessionGuardRejected:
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
                account_id=self.config.account_id, stock_factory=lambda *_: contract, pre_place_check=pre_place,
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
            _require(self.reconciliation.orders == "matched", _REVIEW)
        for index, order in enumerate(plan.orders):
            if index:
                self.control()
                self._observe()
            order = self._prepare(order)
            if not index:
                self._claim(signal_date)
            self.checked_at = None
            before = self.submitted
            try:
                report = self.port.submit_order(order)
            except SessionGuardRejected as exc:
                reasons = exc.__cause__.reasons if isinstance(exc.__cause__, PilotCapRejected) else (exc.reason,)
                grant = self.risk.grant
                try:
                    self.risk.reconcile_submission(
                        reservation_id=self.risk.reservation_id, facts=self.current.risk,
                        outcome=PilotOrderEvidence(grant.attempt_id, None, f"{grant.intent_id}/{grant.order_sha256}"),
                    )
                except PilotCapRejected as refusal:
                    reasons = tuple(dict.fromkeys((*reasons, *refusal.reasons)))
                return self._failed_order("Rejected", reasons)
            except Exception:
                if self.submitted == before:
                    raise
                report = None
            if report and report.status in (
                "PendingSubmit", "ApiPending", "ApiPendingSubmit", "Submitted", "PreSubmitted", "Partial", "PartiallyFilled",
            ):
                grant = self.risk.grant
                r._working[grant.attempt_id] = _WorkingAttempt(self.risk.session, grant, self.acknowledged_ids)
            if report is None or report.status not in ("Submitted", "PreSubmitted", "Filled", "PartiallyFilled"):
                return self._failed_order("Unknown", (_REVIEW,))
            self._record(report.status)
        return PilotCycleResult("completed", (), self._evidence(()))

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
            return self._execute(signal_date)
        except PilotCapRejected as exc:
            try:
                evidence = self._evidence(exc.reasons) if self.reconciliation.orders == "unresolved" else None
            except PilotCapRejected as unavailable:
                return PilotCycleResult("blocked", tuple(dict.fromkeys((*exc.reasons, *unavailable.reasons))), None)
            return PilotCycleResult("blocked", exc.reasons, evidence)
        except V2PreSubmitBlocked as exc:
            return PilotCycleResult("blocked", exc.reason_codes, None)
        except (PilotControlRejected, PilotFuseRejected, SessionGuardRejected) as exc:
            return PilotCycleResult("blocked", (exc.reason,), None)
