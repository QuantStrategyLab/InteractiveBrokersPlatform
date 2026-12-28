"""Pilot plans, runtime inputs and startup validation."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import astuple, dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
import time
from typing import Any

from quant_platform_kit.common._execution_state_writer_identity import DeploymentWriterIdentity
from quant_platform_kit.common.models import OrderIntent
from quant_platform_kit.common.runtime_control_client import PilotControlPermit
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardRejected
from quant_platform_kit.risk.broker_heartbeat import evaluate_broker_heartbeat
from quant_platform_kit.risk.central_halt import evaluate_central_halt
from quant_platform_kit.risk.capital_scaling import CapitalScalingDecision
from quant_platform_kit.risk.fuse_readback_store import PilotFuseSource
from quant_platform_kit.risk.pilot_execution_limits import PilotExecutionLimits
from quant_platform_kit.risk.pilot_live_cap import PilotCapBinding
from quant_platform_kit.risk.v2_policy import load_v2_policy

from .ibkr_flex_source import FlexReport
from .v2_pilot_config import DELAYED, PilotRuntimeConfig, load_pilot_config
from .v2_pilot_coverage import TradeConfirmations
from .v2_pilot_children import ChildLookup
from .v2_pilot_facts import OrderKeys, PilotSnapshot
from .v2_pilot_live_outcomes import _REVIEW, _WorkingAttempts
from .v2_pilot_market import BrokerQuote
from .v2_pilot_quotes import QuoteEvidence, build_quote_reader, wait_for_pacing
from .v2_pilot_rehearsal import PaperApproval, PaperIdentity, PilotNamespace, PilotReconciliation
from .v2_pre_submit_guard import V2PreSubmitGuardConfig, validate_v2_pre_submit_guard_config


_ACK_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class PilotPlan:
    """Output of the protected frozen planner, including its original validity."""
    frozen_targets: Mapping[str, Decimal]
    targets: Mapping[str, Decimal]
    is_valid: bool
    reason_codes: tuple[str, ...]
    orders: tuple[OrderIntent, ...]
    rebalance: bool = True
    mandatory: bool = False


@dataclass(frozen=True, repr=False)
class PilotRuntime:
    """Deployment inputs. Only the scheduler supplies the signal date."""
    guard: V2PreSubmitGuardConfig
    namespace: PilotNamespace
    writer_identity: DeploymentWriterIdentity
    lease_state: str
    binding: PilotCapBinding
    accounts_by_key: Mapping[str, str]
    target_id: str
    approval_id: str
    risk_tier: str
    release: Mapping[str, Any]
    read_document: Callable[[str], str]
    ib: Any
    read_identity: Callable[[], PaperIdentity]
    registration_sha256: str | None
    read_flex: Callable[[], FlexReport]
    read_order_keys: Callable[[], OrderKeys]
    quote_source: str
    read_halt: Callable[[], object]
    read_heartbeats: Callable[[], Sequence[object]]
    build_scaling_reader: Callable[[], Callable[[], CapitalScalingDecision]]
    plan: Callable[[date, PilotSnapshot, PilotExecutionLimits, CapitalScalingDecision, ChildLookup], PilotPlan]
    fuse: PilotFuseSource
    max_observation_gap: timedelta
    now: Callable[[], datetime]
    connection_digest: str = ""
    approval_pins: tuple[tuple[str, str], ...] = ()
    read_trade_confirmations: Callable[[datetime, datetime], TradeConfirmations] | None = None
    # Attests to uninterrupted, account-wide execution delivery on this connection.
    gateway_connected_since: Callable[[], datetime] | None = None
    monotonic: Callable[[], float] = time.monotonic
    ack_timeout_seconds: float = _ACK_TIMEOUT_SECONDS
    # Wait for commission reports of fills before building facts: at least 3 reads spread over this many seconds.
    commission_wait_seconds: float = 60.0
    commission_reads: int = 3
    sleep: Callable[[float], None] = time.sleep
    control_env: Mapping[str, str] | None = None
    paper_permit: Callable[[], PilotControlPermit] | None = None
    live_permit: Callable[[], PilotControlPermit] | None = None
    settle_only: bool = False
    paper_approval: PaperApproval | None = None
    live_namespace: PilotNamespace | None = None
    quote_evidence: QuoteEvidence = field(default_factory=QuoteEvidence, compare=False, repr=False)
    _working: _WorkingAttempts = field(default_factory=dict, compare=False, repr=False)

    def open_quotes(
        self, limits: PilotExecutionLimits, live: tuple[str, ...] | None = None,
    ) -> AbstractContextManager[Callable[[str], BrokerQuote]]:
        if live is not None and self.quote_source != DELAYED:
            wait_for_pacing(limits, self.sleep)
        return build_quote_reader(self.ib, limits=limits, source=self.quote_source,
                                  evidence=self.quote_evidence, live=live or ())

    def verified_identity(self, config: PilotRuntimeConfig, *, capture_only: bool) -> PaperIdentity:
        observed = self.read_identity()
        live = self.guard.mode == "pilot_live"
        mode = "live" if live else "paper"
        _require(observed.broker is self.ib and observed.namespace == self.namespace
                 and observed.account_key == self.binding.account_key
                 and observed.target_id == self.target_id and observed.gateway_mode == mode
                 and observed.permission_source == mode and observed.live_credentials is live
                 and (observed.live_write_access is live or (capture_only and live and observed.live_write_access is False))
                 and tuple(self.ib.managedAccounts()) == (config.account_id,),
                 "PILOT_IDENTITY_MISMATCH")
        return observed

    def approved(self) -> PilotRuntimeConfig:
        return load_pilot_config(
            read_approved_document=self.read_document, binding=self.binding, accounts_by_key=self.accounts_by_key,
            ib_gateway_mode=self.read_identity().gateway_mode, target_id=self.target_id, risk_tier=self.risk_tier,
            approval_id=self.approval_id, spec=load_v2_policy(), now=self.now(),
        )


def _require(ok: bool, reason: str = "PILOT_APPROVAL_INVALID") -> None:
    if not ok:
        raise SessionGuardRejected(reason)


def _require_pilot_wiring(r: PilotRuntime, ns: PilotNamespace, guard) -> None:
    _require(not validate_v2_pre_submit_guard_config(guard))
    _require(isinstance(r.fuse, PilotFuseSource) and isinstance(ns, PilotNamespace)
             and ns.baseline_state.startswith("gs://") and ns.signal_state.startswith("gs://")
             and all(key and key == key.strip() for key in astuple(ns)))
    _require(isinstance(r.quote_source, str) and bool(r.quote_source.strip()))
    _require(all(callable(fn) for fn in (
        r.read_document, r.read_identity, r.read_flex, r.read_order_keys, r.read_halt,
        r.read_heartbeats, r.build_scaling_reader, r.plan, r.now, r.monotonic, r.fuse.gcs_reader,
    )))
    _require(all(callable(getattr(r.ib, method, None)) for method in (
        "managedAccounts", "reqCurrentTime", "reqPositions", "reqAllOpenOrders", "reqExecutions",
        "fills", "reqAccountUpdates", "openTrades", "qualifyContracts", "placeOrder",
    )))
    event = getattr(r.ib, "accountValueEvent", None)
    _require(callable(getattr(event, "connect", None)) and callable(getattr(event, "disconnect", None)))
    _require(r.max_observation_gap > timedelta(0) and r.ib.RequestTimeout > 0)
    _require(r.max_observation_gap % timedelta(seconds=1) == timedelta(0))
    _require({"ibkr_gateway", "market_data", "vps_probe"} <= set(guard.required_heartbeat_sources)
             and not guard.allow_degraded_heartbeat)


def _require_pilot_mode(r: PilotRuntime, ns: PilotNamespace, guard, config: PilotRuntimeConfig) -> None:
    _require(guard.pilot_live_enabled if guard.mode == "pilot_live" else guard.paper_enabled)
    _require_pilot_service(r, ns, guard, config)


def _require_pilot_service(r: PilotRuntime, ns: PilotNamespace, guard, config: PilotRuntimeConfig) -> None:
    if guard.mode == "pilot_live":
        _require(r.control_env is not None and r.paper_permit is None and callable(r.live_permit))
    else:
        approval = r.paper_approval
        _require(r.control_env is None and callable(r.paper_permit) and r.live_permit is None
                 and isinstance(approval, PaperApproval) and approval.service_name == guard.service_name
                 and approval.namespace == ns and approval.limits == config.limits
                 and r.live_namespace is not None and ns.isolated_from(r.live_namespace))


def require_zero_order_day(r: PilotRuntime, plan: PilotPlan, reconciliation: PilotReconciliation) -> None:
    cfg = r.guard
    _require(plan.is_valid and not plan.reason_codes and not plan.targets and not plan.frozen_targets
             and not plan.orders and reconciliation.orders == "matched", _REVIEW)
    try:
        halt = evaluate_central_halt(r.read_halt(), now=r.now(), max_age=cfg.halt_max_age,
                                     clock_skew=cfg.halt_clock_skew)
        heartbeat = evaluate_broker_heartbeat(
            r.read_heartbeats(), required_sources=cfg.required_heartbeat_sources, now=r.now(),
            max_age=cfg.heartbeat_max_age, max_latency_ms=cfg.heartbeat_max_latency_ms,
        )
    except Exception:
        raise SessionGuardRejected("PILOT_FACTS_INCOMPLETE") from None
    _require(not halt.halted, "central_halt")
    _require(heartbeat.healthy, "broker_heartbeat_failed")
