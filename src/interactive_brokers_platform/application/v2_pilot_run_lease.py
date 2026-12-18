"""Non-expiring account exclusion for the whole LIVE or PAPER entry."""

from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar
from datetime import date
import os
from typing import TYPE_CHECKING

from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common._account_run_lease import AccountRunLease, Lease, LeaseHolder
from quant_platform_kit.common._execution_state_writer_identity import DeploymentWriterIdentity
from quant_platform_kit.common.execution_state import (
    AccountSubmissionError, AccountSubmissionGrant, AccountSubmissionSession, ExecutionMarkerStore,
    submission_binding_digest, submission_release_digest,
)
from quant_platform_kit.common.models import ExecutionReport

from .v2_pilot_rehearsal import PilotCycleReceipt
from .v2_pilot_trade_evidence import TradeEvidence

if TYPE_CHECKING:
    from .v2_pilot_runtime import PilotRuntime


REVIEW = "PILOT_BASELINE_OWNER_REVIEW_REQUIRED"
# None outside registration, roll and approval changes. Nested scheduler entries have their own token.
_UNCERTAIN: ContextVar[bool | None] = ContextVar("pilot_uncertain_write", default=None)


def track_writes(*, enabled: bool = True) -> None:
    _UNCERTAIN.set(False if enabled else None)


def _conditional(write, read, document: str) -> bool:
    if _UNCERTAIN.get() is None:
        return write()
    if _UNCERTAIN.get():
        raise AccountSubmissionError(REVIEW)
    # QPK may catch a timeout and attempt a fallback stop. A 412 with our
    # exact bytes can also be a transport retry after a lost acknowledgement.
    _UNCERTAIN.set(True)
    result = write()
    if result is True or (result is False and read() != document):
        _UNCERTAIN.set(False)
        return result
    raise AccountSubmissionError(REVIEW)


class PilotStore(GcsPilotCapStateStore):
    def __init__(self, uri: str, session: PilotSession | None = None):
        super().__init__(uri)
        self.session = session

    def compare_and_set(self, document, version) -> bool:
        if self.session is not None:  # Main cap already checks in _BoundGuard._save.
            self.session.require_writer_authority()
        cas = super().compare_and_set
        return _conditional(lambda: cas(document, version), lambda: self.load()[0], document)


class _JournalObjects:
    def __init__(self, objects):
        self.objects = objects

    def __getattr__(self, name):
        return getattr(self.objects, name)

    def create_text(self, uri, data, content_type):
        return _conditional(lambda: self.objects.create_text(uri, data, content_type),
                            lambda: self.objects.read_text(uri), data)


class PilotJournalStore(ExecutionMarkerStore):
    def _object_store(self):
        objects = super()._object_store()
        return objects if _UNCERTAIN.get() is None else _JournalObjects(objects)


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
                   invoke: Callable[[Lease], PilotCycleReceipt], trade: TradeEvidence) -> PilotCycleReceipt:
    def blocked(reason: str) -> PilotCycleReceipt:
        return PilotCycleReceipt("blocked", (reason,), trade.evidence((reason,), interrupted=True), signal_date,
                                 runtime.approval_id, "", runtime.risk_tier, "", None)

    try:
        manager = _manager(runtime, purpose)
    except Exception:
        return blocked("PILOT_WRITER_AUTHORITY_UNAVAILABLE")
    try:
        lease = manager.acquire(purpose)
    except Exception:
        return blocked("PILOT_RUN_LEASE_UNAVAILABLE")

    token = _UNCERTAIN.set(None)
    body_error: BaseException | None = None
    try:
        try:
            manager.assert_held(lease)
            manager.journal.require_writer_authority()
        except AccountSubmissionError:
            return blocked("PILOT_WRITER_AUTHORITY_UNAVAILABLE")
        receipt = invoke(lease)
        return blocked(REVIEW) if _UNCERTAIN.get() else receipt
    except BaseException as exc:
        body_error = exc
        raise
    finally:
        uncertain = _UNCERTAIN.get()
        _UNCERTAIN.reset(token)
        try:
            # A missing risk stop prevents re-entry without replacing the trade receipt.
            if not uncertain and not trade.hold_lease and not trade.observation_pending:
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
