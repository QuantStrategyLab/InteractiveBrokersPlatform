"""Non-expiring account exclusion for the whole LIVE or PAPER entry."""

from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar
from datetime import date
import os
from typing import TYPE_CHECKING

from quant_platform_kit.common._account_run_lease import AccountRunLease, Lease, LeaseHolder
from quant_platform_kit.common._execution_state_writer_identity import DeploymentWriterIdentity
from quant_platform_kit.common.execution_state import (
    AccountSubmissionError, AccountSubmissionGrant, AccountSubmissionSession, ExecutionMarkerStore,
    submission_binding_digest, submission_release_digest,
)
from quant_platform_kit.common.models import ExecutionReport

from .v2_pilot_rehearsal import PilotCycleReceipt

if TYPE_CHECKING:
    from .v2_pilot_runtime import PilotRuntime


def _instance() -> str:
    instance = os.getenv("K_INSTANCE_ID") or os.getenv("INSTANCE_ID")
    if instance:
        return instance
    if os.getenv("K_REVISION"):
        try:
            from google.auth.compute_engine import _metadata
            from google.auth.transport.requests import Request

            return str(_metadata.get(Request(), "instance/id", retry_count=1, timeout=1))
        except Exception:
            pass  # Diagnostic only. The random run ID and storage version prove ownership.
    return "unknown"


def _manager(runtime: PilotRuntime, purpose: str) -> AccountRunLease:
    identity, ns = runtime.writer_identity, runtime.namespace
    if (not isinstance(identity, DeploymentWriterIdentity) or identity.service_name != runtime.guard.service_name
            or not ns.execution_marker.startswith("gs://") or ns.account_id != runtime.guard.account_id):
        raise AccountSubmissionError("invalid pilot writer binding")
    profile = runtime.binding.strategy_id
    journal = AccountSubmissionSession(
        ExecutionMarkerStore(local_dir=None, cloud_prefix_uri=ns.execution_marker),
        broker="ibkr", account_id=ns.account_id, owner_id=profile, profile=profile,
        intent_id=submission_binding_digest({"entry": purpose}), release_id=submission_release_digest(runtime.release),
        clock=runtime.now, writer_identity=identity,
    )
    holder = LeaseHolder(identity.service_name, os.getenv("K_REVISION") or "unknown", _instance())
    manager = AccountRunLease(journal, holder)
    if manager.uri != runtime.lease_state:
        raise AccountSubmissionError("invalid pilot lease binding")
    # M6 deployment ownership is read-only here. Reject a foreign generation
    # before even creating a lease. Writing sessions check both again.
    journal.require_writer_authority()
    return manager


def run_with_lease(runtime: PilotRuntime, signal_date: date, purpose: str,
                   invoke: Callable[[Lease], PilotCycleReceipt]) -> PilotCycleReceipt:
    def blocked(reason: str) -> PilotCycleReceipt:
        return PilotCycleReceipt("blocked", (reason,), None, signal_date, runtime.approval_id, "",
                                 runtime.risk_tier, "", None)

    try:
        manager = _manager(runtime, purpose)
    except Exception:
        return blocked("PILOT_WRITER_AUTHORITY_UNAVAILABLE")
    try:
        lease = manager.acquire(purpose)
    except Exception:
        return blocked("PILOT_RUN_LEASE_UNAVAILABLE")

    body_error: BaseException | None = None
    try:
        try:
            manager.assert_held(lease)
            manager.journal.require_writer_authority()
        except AccountSubmissionError:
            return blocked("PILOT_WRITER_AUTHORITY_UNAVAILABLE")
        return invoke(lease)
    except BaseException as exc:
        body_error = exc
        raise
    finally:
        try:
            # release rechecks the exact run and version before its CAS.
            manager.release(lease)
        except BaseException:
            if body_error is None:
                raise
            body_error.add_note("PILOT_RUN_LEASE_UNCONFIRMED")


# A later partial fill must use QPK's original session and consumed grant.
# Only this observation can use the new entry's lease. Never mutate the
# original session, move the grant to a new session or renew dispatch rights.
_PARTIAL: ContextVar[tuple[PilotSession, Lease] | None] = ContextVar("pilot_partial", default=None)


class PilotSession(AccountSubmissionSession):
    def record_partial(self, current: AccountSubmissionSession, grant: AccountSubmissionGrant,
                       report: ExecutionReport) -> None:
        lease = current._run_lease
        if (lease is None or self._run_lease is None or lease.manager.uri != self._run_lease.manager.uri
                or current._deployment_identity != self._deployment_identity):
            raise AccountSubmissionError("partial observation binding mismatch")
        token = _PARTIAL.set((self, lease))
        try:
            self.require_writer_authority()
            self.record_observation(grant, report)
        finally:
            _PARTIAL.reset(token)

    def _require_run_lease(self) -> None:
        partial = _PARTIAL.get()
        if partial is not None and partial[0] is self:
            lease = partial[1]
            lease.manager.assert_held(lease)
        else:
            super()._require_run_lease()
