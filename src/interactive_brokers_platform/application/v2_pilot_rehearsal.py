"""Protected PAPER rehearsal bindings and pilot cycle evidence."""

from __future__ import annotations

from dataclasses import astuple, dataclass, field
from datetime import date, datetime
from decimal import Decimal
import re
from typing import Literal, Protocol

from quant_platform_kit.common.session_guarded_execution_port import SessionGuardRejected
from quant_platform_kit.risk.pilot_execution_limits import PilotExecutionLimits, PilotQuote

from .v2_pre_submit_guard import (
    V2PreSubmitGuardConfig,
    validate_v2_pre_submit_guard_config,
)


@dataclass(frozen=True, repr=False)
class PilotNamespace:
    """Canonical resource identities from protected configuration, never credentials."""

    gateway_session: str
    account_id: str
    trading_switch: str
    execution_marker: str
    capital_state: str
    stop_object: str
    baseline_state: str
    signal_state: str

    def __post_init__(self) -> None:
        # Only the marker store strips slashes (like ``_parse_cloud_uri``), so
        # bindings treat its trailing-slash variants as one resource. The cap
        # and stop objects keep their exact identity for their own contracts.
        value = self.execution_marker
        if isinstance(value, str) and value.startswith(("gs://", "s3://")):
            scheme, _, rest = value.partition("://")
            bucket, _, prefix = rest.partition("/")
            object.__setattr__(self, "execution_marker", f"{scheme}://{bucket}/{prefix.strip('/')}".rstrip("/"))

    def isolated_from(self, live: PilotNamespace) -> bool:
        paper_ids, live_ids = astuple(self), astuple(live)
        if not all(isinstance(key, str) and key and key == key.strip() for key in paper_ids + live_ids):
            return False
        paper, other = [_canonical_resource(key) for key in paper_ids], [_canonical_resource(key) for key in live_ids]
        return len(set(paper)) == len(paper) and not any(
            _overlaps(left, right) for left in paper for right in other
        )


def _canonical_resource(value: str) -> str:
    """Mirror the storage layer (strip slashes) and also fold case and double slashes."""

    scheme, sep, rest = value.casefold().partition("://")
    if not sep:
        return value.casefold().strip("/")
    return scheme + sep + "/".join(part for part in rest.split("/") if part)


def _overlaps(left: str, right: str) -> bool:
    return left == right or left.startswith(right + "/") or right.startswith(left + "/")


@dataclass(frozen=True, repr=False)
class PaperApproval:
    """Verified by the PAPER factory independently of the live permission source."""

    namespace: PilotNamespace
    limits: PilotExecutionLimits
    service_name: str

    def require_fresh_quote(self, quote: PilotQuote, *, now: datetime) -> None:
        age = Decimal(str((now - quote.as_of).total_seconds()))
        if not 0 <= age <= self.limits.max_quote_age_seconds:
            raise SessionGuardRejected("PILOT_QUOTE_INVALID")


@dataclass(frozen=True, repr=False)
class PaperIdentity:
    """Observed on the bound execution adapter before starting the cycle."""

    namespace: PilotNamespace
    account_key: str
    target_id: str
    gateway_mode: str
    permission_source: str
    live_credentials: bool
    live_write_access: bool
    broker: object | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class RehearsalWindow:
    scenario: str
    starts_at: datetime
    ends_at: datetime
    expected_status: Literal["completed", "blocked", "unknown"]
    expected_reasons: tuple[str, ...]
    expected_submissions: int


@dataclass(frozen=True)
class PilotOrderResult:
    """One plan decision, including attempts without an acknowledged broker result."""

    limit_checks: tuple[tuple[str, str], ...]
    state_version: str
    reservation_id: str | None
    attempt_id: str | None
    control_version: str | None
    final_stop_check_at: datetime | None
    outcome: str


@dataclass(frozen=True)
class PilotReconciliation:
    """Per-source conclusions. None means the check was not performed."""

    orders: str | None = None
    fills: str | None = None
    cash: str | None = None
    positions: str | None = None
    commissions: str | None = None
    corporate_actions: str | None = None


def public_reason(reason: str) -> str:
    code = reason.partition(":")[0]
    return code if re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code) else "PILOT_REASON_REDACTED"


@dataclass(frozen=True)
class PilotCheck:
    value: str | None = None
    limit: str | None = None
    result: str = "not_checked"


@dataclass
class PilotChecks:
    order_notional_usd: PilotCheck = PilotCheck()
    daily_turnover_usd: PilotCheck = PilotCheck()
    settled_cash_usd: PilotCheck = PilotCheck()
    capital_usd: PilotCheck = PilotCheck()
    limit_deviation: PilotCheck = PilotCheck()
    facts_age_seconds: PilotCheck = PilotCheck()
    clock_offset_seconds: PilotCheck = PilotCheck()
    quote_age_seconds: dict[str, PilotCheck] = field(default_factory=dict)
    fuse_sha256: str | None = None
    control_revision: int | None = None
    risk_revision: int | None = None
    stop_revision: int | None = None


@dataclass
class PilotDecision:
    """Stage A selects at most one new child per call."""
    decision_id: str
    approval_id: str
    approval_pins: tuple[tuple[str, str], ...] = ()
    cap_digest: str | None = None
    reservation_id: str | None = None
    attempt_id: str | None = None
    pre_trade: PilotChecks = field(default_factory=PilotChecks)
    final: PilotChecks | None = None
    outcome: str | None = None
    final_check_completed: bool = False
    final_check_reasons: tuple[str, ...] = ()
    settle_only: dict[str, str] | None = None


@dataclass(frozen=True)
class PilotSettlement:
    attempt_id: str
    status: str
    filled_quantity: str


@dataclass(frozen=True)
class PilotCycleEvidence:
    """Protected record. Missing observations are distinct from measured zeroes."""

    cycle_id: str | None
    trade_date: date | None
    planned: int | None
    reserved: int | None
    submitted: int | None
    rejected: int | None
    facts_from: datetime | None
    facts_through: datetime | None
    quote_age_seconds: float | None
    clock_skew_seconds: float | None
    fuse_as_of: datetime | None
    orders: tuple[PilotOrderResult, ...]
    unresolved: int | None
    reconciliation: PilotReconciliation
    alerts: tuple[str, ...]
    smoke: bool = False
    place_calls: int | None = None
    cancel_calls: int | None = None
    count_states: dict[str, str] = field(default_factory=dict)
    decision: PilotDecision | None = None
    settlements: tuple[PilotSettlement, ...] = ()
    close_proofs: tuple[tuple[date, str], ...] = ()


@dataclass(frozen=True)
class PilotCycleResult:
    status: Literal["completed", "blocked", "unknown"]
    reasons: tuple[str, ...]
    evidence: PilotCycleEvidence | None = field(repr=False)


@dataclass(frozen=True)
class PilotCycleReceipt(PilotCycleResult):
    signal_date: date
    approval_id: str = field(repr=False)
    strategy_version: str = field(repr=False)
    risk_tier: str = field(repr=False)
    calendar_version: str = field(repr=False)
    rehearsal: RehearsalWindow | None = field(repr=False)
    call_id: str = field(default="", repr=False)
    submitted: bool | None = field(init=False)
    broker_terminal: bool = field(init=False)
    reconciled: bool = field(init=False)

    def __post_init__(self) -> None:
        e = self.evidence
        places = e.place_calls if e else None
        decision = e.decision if e else None
        if decision:
            object.__setattr__(self, "call_id", decision.decision_id)
        # A new placement always awaits a later settlement, even on an immediate fill.
        settled = bool(e and e.settlements and not (decision and decision.attempt_id))
        terminal = bool(places and decision and decision.outcome in (
            "Filled", "Rejected", "rejected", "Cancelled", "ApiCancelled",
        ))
        object.__setattr__(self, "submitted", places > 0 if places is not None else None)
        object.__setattr__(self, "broker_terminal", terminal or settled)
        object.__setattr__(self, "reconciled", settled)


class StrictPilotCycle(Protocol):
    """Inject the shared guarded cycle, never an unguarded broker submit callback.

    The factory binds the frozen planner, loss and reservation guards, submission
    journal, final checks, reconciliation and alerts to the observed adapter.
    Control reads must use the independent PAPER permission source.
    """

    limits: PilotExecutionLimits

    def read_identity(self) -> PaperIdentity: ...

    def run(
        self, *, signal_date: date, approval: PaperApproval, guard: V2PreSubmitGuardConfig,
    ) -> PilotCycleResult:
        """Call approval.require_fresh_quote with a fresh clock reading after
        qualification and all blocking checks, immediately before each placeOrder.
        """
        ...


@dataclass(frozen=True, repr=False)
class PilotRehearsalRuntime:
    guard: V2PreSubmitGuardConfig
    approval: PaperApproval
    live_namespace: PilotNamespace
    strict_cycle: StrictPilotCycle
    rehearsal: RehearsalWindow | None = None

    def paper_errors(self) -> tuple[str, ...]:
        config = self.guard
        errors = validate_v2_pre_submit_guard_config(config)
        if errors:
            return errors
        if config.mode != "paper" or config.paper_enabled is not True:
            return ("PILOT_PAPER_REQUIRED",)
        approved = self.approval.namespace
        if (
            config.account_id != approved.account_id
            or config.service_name != self.approval.service_name
            or self.approval.limits.cap_record.binding.broker != "ibkr"
            or not approved.isolated_from(self.live_namespace)
        ):
            return ("PILOT_APPROVAL_INVALID",)
        observed = self.strict_cycle.read_identity()
        if (
            observed.namespace != approved
            or observed.account_key != self.approval.limits.cap_record.binding.account_key
            or observed.target_id != self.approval.limits.target_id
            or observed.gateway_mode != "paper"
            or observed.permission_source != "paper"
            or observed.live_credentials is not False
            or observed.live_write_access is not False
        ):
            return ("PILOT_PAPER_REQUIRED",)
        return ()
