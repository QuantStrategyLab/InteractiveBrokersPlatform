"""Offline PAPER wiring. Only synthetic facts and temporary local state."""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from typing import Literal

from quant_platform_kit.common import session_guarded_execution_port as sessions
from quant_platform_kit.common.execution_state import AccountSubmissionSession, ExecutionMarkerStore
from quant_platform_kit.common.models import ExecutionReport, OrderIntent
from quant_platform_kit.common.pilot_cap_guarded_execution_port import (
    PilotAccountFacts, PilotCapRejected, StrictPilotCapGuardedExecutionPort,
)
from quant_platform_kit.common.pilot_cap_state_store import FilePilotCapStateStore
from quant_platform_kit.common.pilot_reservations import (
    PilotFill, PilotOrderEvidence, PilotReservationGuard, PilotRiskFacts,
)
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardRejected
from quant_platform_kit.risk.pilot_execution_limits import (
    PilotExposureFacts, PilotLossFacts, PilotQuote, parse_pilot_execution_limits,
)
from quant_platform_kit.risk.pilot_live_cap import PilotCapBinding, parse_pilot_cap_record
from quant_platform_kit.risk.v2_policy import load_v2_policy

from interactive_brokers_platform.application.v2_pilot_rehearsal import (
    PaperApproval, PaperIdentity, PilotCycleEvidence, PilotCycleResult, PilotNamespace,
    PilotOrderResult, PilotReconciliation, PilotRehearsalRuntime,
)
from interactive_brokers_platform.application.v2_pre_submit_guard import V2PreSubmitGuardConfig

from tests.test_v2_pilot_config import PRODUCTS

NOW = datetime(2026, 12, 8, 15, tzinfo=timezone.utc)
PAPER = PilotNamespace("paper-session", "DU0000", "paper-switch", "markers", "cap", "paper-stop", "paper-baseline", "paper-signals")
LIVE = PilotNamespace("other-session", "other-account", "other-switch", "other-marker", "other-cap", "other-stop", "other-baseline", "other-signals")
CONFIG = V2PreSubmitGuardConfig("paper", "pilot-paper", PAPER.account_id, paper_enabled=True)
ORDER = OrderIntent("QLD", "buy", 2, "limit", 50, "DAY", PAPER.account_id)
SPEC = load_v2_policy()
BINDING = PilotCapBinding("paper-strategy", SPEC.spec_digest, "ibkr", "paper-key")
REVIEW = "PILOT_RECONCILIATION_REQUIRED"
STOP = "PILOT_STOP_ACTIVE"


def approval():
    signed = "2026-01-01T00:00:00Z"
    expires = "2027-01-01T00:00:00Z"
    common = dict(asdict(BINDING), signed_at=signed, valid_until=expires, current_step=1)
    record = json.dumps({
        **common, "schema_version": "pilot-live-cap.v1", "signed_by": "owner",
        "steps": [{"step": 1, "max_capital": "1000", "max_loss": "50"}],
    })
    cap = parse_pilot_cap_record(record)
    raw = json.dumps({
        **common, **PRODUCTS, "schema_version": "pilot-execution-limits.v1", "stage": "A",
        "strategy_version": SPEC.spec["spec_version"], "target_id": "paper-target",
        "approval_id": "paper-approval", "cap_record_digest": cap.digest,
        "risk_tier": "BALANCED_COMPOUNDING", "lambda_ref": 0.65, "initial_nav_usd": "1000",
        "max_order_notional_usd": "100", "max_daily_turnover_usd": "150",
        "max_daily_loss_usd": "20", "pnl_tolerance_usd": "0.01",
        "allowed_symbols": ["QLD"], "max_position_usd_by_symbol": {"QLD": "300"},
        "nominal_caps": {"QLD": 0.3}, "product_leverage_factors": {"QLD": 2},
        "total_nominal_exposure_cap": 1, "total_effective_exposure_cap": 1, "max_positions": 1,
        "cash_reserve_usd": "2", "fee_buffer_usd": "1", "no_trade_band_bps": 0,
        "max_half_spread_bps": 10, "max_limit_deviation_bps": 50,
        "max_quote_age_seconds": 10, "max_clock_skew_seconds": 2, "max_clock_rtt_ms": 1000,
        "max_facts_age_seconds": 30, "max_fuse_age_seconds": 120,
        "daily_loss_recovery": "next-day-review", "max_loss_reapproval": "owner-review",
        "stop_recovery": "owner-review", "allowed_quote_sources": ["feed"],
        "fuse_source": "control", "calendar_version": "nyse-test", "risk_acceptance_ids": [],
    })
    limits = parse_pilot_execution_limits(raw, binding=BINDING, cap_record=cap, spec=SPEC, now=NOW)
    return record, PaperApproval(PAPER, limits, CONFIG.service_name)


RECORD, APPROVAL = approval()


def snapshot(now: datetime, nav=1000, held=2) -> PilotRiskFacts:
    key = BINDING.account_key
    loss = PilotLossFacts(key, "USD", now, True, D(1000), D(nav), D(0), D(0),
                          D(nav - 1000), D(0), D(0), D(0), True)
    account = PilotAccountFacts(now, D(100), D(nav - 1000), D(0), {"QLD": D(held)})
    quote = PilotQuote("QLD", D("49.95"), D(50), "USD", "feed", now)
    exposure = PilotExposureFacts(key, PAPER.account_id, now.date(), now, D(nav),
                                  {"QLD": D(held)}, {"QLD": quote}, (), D(0), True)
    return PilotRiskFacts(account, exposure, loss, (), now, D(50))


class FakeIB:
    """Final adapter with fault injection before and after the actual write."""

    def __init__(self, now: datetime = NOW):
        self.identity = PaperIdentity(PAPER, BINDING.account_key, APPROVAL.limits.target_id,
                                      "paper", "paper", False, False)
        self.now = now
        self.clock_skew = 0
        self.timezone = "America/New_York"
        self.connected = self.scheduled = self.running = True
        self.paused = self.timeout = self.partial = False
        self.control = {"configured": True, "authenticated": True, "role": "active", "version": 1}
        self.facts = snapshot(now)
        self.writes: list[OrderIntent] = []
        self.working: list[str] = []
        self.approval: PaperApproval
        self.control_version: str | None = None
        self.checked_at: datetime | None = None
        self.on_qualify = self.after_write = lambda: None

    def read_control(self):
        if self.control.get("timeout"):
            raise TimeoutError()
        if not self.control.get("authenticated"):
            raise PermissionError()
        return self.control

    def check_control(self, *, final=False):
        self.control_version = None
        self.checked_at = None
        try:
            control = self.read_control()
        except OSError:
            raise SessionGuardRejected("PILOT_CONTROL_UNAVAILABLE") from None
        version = control.get("version")
        if version is not None:
            self.control_version = str(version)
        if final:
            self.checked_at = self.now
        if self.paused:
            raise SessionGuardRejected(STOP)
        if not control.get("configured") or control.get("role") != "active" or version != 1:
            raise SessionGuardRejected("PILOT_CONTROL_UNAVAILABLE")

    def submit_order(self, order: OrderIntent) -> ExecutionReport:
        self.on_qualify()
        self.check_control(final=True)
        if not self.connected:
            raise SessionGuardRejected("PILOT_GATEWAY_UNAVAILABLE")
        if self.timezone != "America/New_York" or abs(self.clock_skew) > APPROVAL.limits.max_clock_skew_seconds:
            raise SessionGuardRejected("PILOT_CLOCK_INVALID")
        sessions.SessionGuardedExecutionPort(
            self, now=lambda: sessions.datetime.fromisoformat(self.now.isoformat()),
        ).require_open_now()
        quote = self.facts.exposure.quotes[order.symbol]
        if quote.ask is None or quote.ask - quote.bid > D("0.002") * quote.ask:
            raise SessionGuardRejected("PILOT_QUOTE_INVALID")
        self.approval.require_fresh_quote(quote, now=self.now)
        return self.placeOrder(order)

    def placeOrder(self, order: OrderIntent) -> ExecutionReport:
        self.writes.append(order)
        self.working.append("paper-order")
        self.after_write()
        if self.timeout:
            raise TimeoutError()
        return ExecutionReport(order.symbol, order.side, order.quantity,
                               "PartiallyFilled" if self.partial else "Submitted",
                               1 if self.partial else 0, 49 if self.partial else None, "paper-order")

    def cancel_all(self):
        self.working.clear()


class FakeCycle:
    limits = APPROVAL.limits

    def __init__(self, root: Path, ib: FakeIB, *, intent="a", initialize=True):
        self.ib = ib
        self.plan = (ORDER,)
        self.calls = 0
        self.store = FilePilotCapStateStore(root / PAPER.capital_state)
        session = AccountSubmissionSession(
            ExecutionMarkerStore(local_dir=root / PAPER.execution_marker),
            broker="ibkr", account_id=PAPER.account_id, owner_id="paper-owner",
            profile=CONFIG.service_name, intent_id=intent * 64, release_id="b" * 64,
        )
        self.risk = PilotReservationGuard(
            session=session, limits=APPROVAL.limits, load_record=lambda: RECORD,
            state_store=self.store, now=lambda: ib.now, max_observation_gap=timedelta(minutes=2),
            initialized_store=FilePilotCapStateStore(root / (PAPER.capital_state + ".initialized")),
        )
        if initialize:
            decision = self.risk.initialize(approval_id=APPROVAL.limits.approval_id, facts=snapshot(ib.now))
            assert not decision.reasons
        self.runtime = PilotRehearsalRuntime(CONFIG, APPROVAL, LIVE, self)

    def read_identity(self) -> PaperIdentity:
        return self.ib.identity

    def reconcile_working(self):
        item = self.risk.read_state().pending[-1]
        assert item.attempt_id
        facts = self.ib.facts
        working = item.order
        fills = ()
        if self.ib.partial:
            working = replace(working, quantity=D(1), notional_bound=D(50))
            fills = (PilotFill("paper-fill", working.order_key, D(1), D(49)),)
        exposure = replace(facts.exposure, working=(working,), filled_turnover_usd=D(49 if fills else 0))
        self.ib.facts = replace(facts, exposure=exposure, fills=fills)
        self.risk.reconcile_submission(
            reservation_id=item.reservation_id, facts=self.ib.facts,
            outcome=PilotOrderEvidence(item.attempt_id, "paper-order", working.order_key),
        )

    def run(self, *, signal_date: date, approval: PaperApproval, guard: V2PreSubmitGuardConfig):
        assert approval == APPROVAL and guard == CONFIG
        self.calls += 1
        ib = self.ib
        ib.approval = approval
        before = len(ib.writes)
        port = StrictPilotCapGuardedExecutionPort(
            ib, delegate_account_id=guard.account_id, guard=self.risk, load_facts=lambda _: ib.facts,
        )
        orders = []
        reconciled = False
        reasons: tuple[str, ...] = ()
        status: Literal["completed", "blocked", "unknown"] = "completed"
        for order in self.plan:
            prior = len(self.risk.read_state().pending)
            writes = len(ib.writes)
            outcome, status, reasons, done = self._attempt(port, order, writes, status, reasons)
            reconciled = reconciled or done
            pending = self.risk.read_state().pending
            item = pending[-1] if len(pending) > prior else None
            orders.append(PilotOrderResult(
                (("risk", reasons[0] if reasons else "allowed"),), str(self.store.load()[1]),
                item.reservation_id if item else None, item.attempt_id if item else None,
                ib.control_version, ib.checked_at, outcome,
            ))
            if reasons:
                break
        evidence = self._evidence(before, orders, reconciled, status, reasons)
        return PilotCycleResult(status, reasons, evidence)

    def _attempt(self, port, order, writes, status, reasons):
        ib = self.ib
        done = False
        try:
            ib.check_control()
            if not ib.scheduled or not ib.running:
                raise SessionGuardRejected(STOP)
            outcome = port.submit_order(order).status
            self.reconcile_working()
            done = True
        except (PilotCapRejected, SessionGuardRejected) as exc:
            reasons = exc.reasons if isinstance(exc, PilotCapRejected) else (exc.reason,)
            if len(ib.writes) != writes:
                status, outcome, reasons = "unknown", "UNKNOWN", (REVIEW,)
            else:
                status, outcome = "blocked", "Rejected"
        except TimeoutError:
            status, outcome, reasons = "unknown", "UNKNOWN", (REVIEW,)
        return outcome, status, reasons, done

    def _evidence(self, before, orders, reconciled, status, reasons):
        ib = self.ib
        facts = ib.facts
        quote = facts.exposure.quotes.get("QLD")
        unresolved = len(self.risk.read_state().pending)
        order_check = ("pending" if unresolved else "clear") if reconciled else None
        evidence = PilotCycleEvidence(
            cycle_id=self.risk.session.intent_id, trade_date=ib.now.date(), planned=len(self.plan),
            reserved=sum(o.reservation_id is not None for o in orders), submitted=len(ib.writes) - before,
            rejected=int(status == "blocked"), facts_from=facts.continuous_since,
            facts_through=facts.account.observed_at,
            quote_age_seconds=(ib.now - quote.as_of).total_seconds() if quote else None,
            clock_skew_seconds=ib.clock_skew, fuse_as_of=None, orders=tuple(orders),
            unresolved=unresolved, reconciliation=PilotReconciliation(order_check),
            alerts=reasons,
        )
        return evidence
