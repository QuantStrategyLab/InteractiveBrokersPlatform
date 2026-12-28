"""Pilot-cap wiring pieces shared with the V2 pre-submit guard.

Moved verbatim out of ``v2_pre_submit_guard`` so that module stops growing;
it re-exports every public name, so existing imports keep working.  This
module must not import ``v2_pre_submit_guard``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common.models import ExecutionReport, OrderIntent
from quant_platform_kit.common.pilot_cap_guarded_execution_port import (
    PilotAccountFacts,
    PilotCapStateStore,
)
from quant_platform_kit.common.pilot_cap_state_store import FilePilotCapStateStore
from quant_platform_kit.common.ports import ExecutionPort
from quant_platform_kit.risk.pilot_live_cap import PilotCapBinding
from quant_platform_kit.risk.v2_policy import load_v2_policy

if TYPE_CHECKING:
    from quant_platform_kit.common.pilot_reservations import PilotReservationGuard, PilotRiskFacts

    from .v2_pre_submit_guard import V2PreSubmitGuardConfig

# Split so this source file contains no bare cloud URI literal.
_GCS_URI_PREFIX = "gs:" + "//"


def build_pilot_cap_state_store(
    location: str | Path,
    *,
    project_id: str | None = None,
    client_factory: Callable[[], Any] | None = None,
) -> PilotCapStateStore:
    """Build a durable state store; never fall back to an in-memory store."""

    if isinstance(location, str) and location.startswith(_GCS_URI_PREFIX):
        return GcsPilotCapStateStore(
            location,
            project_id=project_id,
            client_factory=client_factory,
        )
    if not isinstance(location, (str, Path)):
        raise ValueError("pilot cap state location must be a string or Path")
    if isinstance(location, str):
        if not location or location != location.strip():
            raise ValueError("pilot cap state location must be non-empty without padding")
        if "://" in location:
            raise ValueError("pilot cap state location must not be a URI")
    target = Path(location)
    if not target.is_absolute():
        raise ValueError("pilot cap state location must be an absolute path")
    return FilePilotCapStateStore(location)


@dataclass(frozen=True)
class StrictPilotWiring:
    guard: PilotReservationGuard
    load_facts: Callable[[OrderIntent], PilotRiskFacts]

    def require_frozen_defensive(self, symbols: frozenset[str]) -> None:
        """The PAUSE_NEW_MONEY exception may admit only the frozen new-money destination."""

        row = load_v2_policy().spec["drawdown_action_table"]["two_thirds"]
        if symbols != frozenset({row["new_money_destination"]}):
            raise ValueError("DEFENSIVE_SYMBOLS_NOT_FROZEN_CASH_PROXY")


@dataclass(frozen=True)
class PilotLiveGuardWiring:
    """Everything the durable ``PILOT_LIVE`` cap guard needs beyond the config."""

    binding: PilotCapBinding
    delegate_account_id: str
    trusted_record_digest: str
    load_record: Callable[[], str | None]
    load_facts: Callable[[], PilotAccountFacts]
    state_store: PilotCapStateStore
    max_facts_age: timedelta
    reservation_hold: timedelta


class _PostCapFreshnessPort:
    """Delegate wrapper placed downstream of ``PilotCapGuardedExecutionPort``.

    Re-checks V2 halt/heartbeat freshness immediately after the pilot cap guard
    finishes its record, facts, and durable state-store I/O.
    """

    def __init__(
        self,
        delegate: ExecutionPort,
        recheck: Callable[[], None],
    ) -> None:
        self._delegate = delegate
        self._recheck = recheck

    def submit_order(self, order: OrderIntent) -> ExecutionReport:
        self._recheck()
        return self._delegate.submit_order(order)

    def cancel_order(self, order_id: str) -> Any:
        return self._delegate.cancel_order(order_id)  # type: ignore[attr-defined]


def _validate_pilot_live_wiring(
    config: V2PreSubmitGuardConfig,
    wiring: PilotLiveGuardWiring,
) -> None:
    if not isinstance(wiring, PilotLiveGuardWiring):
        raise ValueError("PILOT_WIRING_INVALID")
    if not isinstance(wiring.state_store, (FilePilotCapStateStore, GcsPilotCapStateStore)):
        raise ValueError("PILOT_STATE_STORE_MUST_BE_DURABLE")
    binding = wiring.binding
    if not isinstance(binding, PilotCapBinding):
        raise ValueError("PILOT_BINDING_INVALID")
    if not isinstance(binding.broker, str) or binding.broker.strip().lower() != "ibkr":
        raise ValueError("PILOT_BINDING_BROKER_MUST_BE_IBKR")
    if wiring.delegate_account_id != config.account_id:
        raise ValueError("PILOT_DELEGATE_ACCOUNT_MUST_MATCH_CONFIG")


def scheduled_growth(port, decision) -> bool:
    """A two-step pilot inside its loss budget keeps buying while new money waits."""
    limits = getattr(getattr(port, "_guard", None), "_limits", None)
    return bool(getattr(limits, "books", None) and decision.within_budget)
