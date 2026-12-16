"""Pinned approvals and measured identity for the IB pilot runtime.

This supplies read-only status and signal inputs.
It never submits orders.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
import hashlib
import hmac
import os
from typing import Any, NamedTuple
import weakref

from quant_platform_kit.risk.v2_policy import load_v2_policy

from .v2_paper_execute_route import PAPER_PORTS, load_halt_marker
from .v2_pilot_config import PilotRuntimeConfig, load_pilot_config
from .v2_pilot_rehearsal import PaperIdentity
from .v2_pilot_signals import PilotSignals
from .v2_pilot_status import PilotStatusInputs, status_inputs
from .v2_pilot_wiring_config import APPROVED_DOCUMENTS, PilotDeployment, PilotWiringError

CONTROL_TOKEN_ENV = "RUNTIME_CONTROL_CONFIG_READ_TOKEN"


class _ConnectionRecord(NamedTuple):
    """Facts captured inside ``connect_broker`` at connect time.

    A tuple has no instance ``__dict__`` and rejects ``object.__setattr__``,
    so a registered record cannot be rewritten in place.
    """

    ib: Any
    requested_port: int
    readonly: bool


_ISSUED: weakref.WeakKeyDictionary[BrokerSession, _ConnectionRecord] = weakref.WeakKeyDictionary()
_ISSUE_TOKEN = object()


class BrokerSession:
    """Opaque handle. Connection facts live only in the module registry, never on this object.

    It has no attributes to assign and cannot be built, copied or replaced
    outside ``connect_broker``.
    """

    __slots__ = ("__weakref__",)

    def __init__(self, token: object) -> None:
        if token is not _ISSUE_TOKEN:
            raise PilotWiringError("broker_session_forged")

    def __copy__(self) -> BrokerSession:
        raise PilotWiringError("broker_session_forged")

    __deepcopy__ = __replace__ = lambda self, *args, **kwargs: self.__copy__()

    def __reduce_ex__(self, protocol: object) -> Any:
        raise PilotWiringError("broker_session_forged")


def _record(broker: object) -> _ConnectionRecord | None:
    return _ISSUED.get(broker) if type(broker) is BrokerSession else None


def connect_broker(
    connector: Callable[..., Any], *, host: str, port: int, client_id: int, timeout: int, readonly: bool,
) -> BrokerSession:
    ib = connector(host, port, client_id, timeout=timeout, readonly=readonly)
    session = BrokerSession(_ISSUE_TOKEN)
    _ISSUED[session] = _ConnectionRecord(ib, port, readonly)
    return session


def read_gcs_object(uri: str) -> bytes:
    from google.cloud import storage

    bucket, _, blob = uri.removeprefix("gs://").partition("/")
    return storage.Client().bucket(bucket).blob(blob).download_as_bytes()


@dataclass(frozen=True, repr=False)
class PilotWiring:
    """Built only from a ``PilotDeployment``. Later PRs assemble the runtime from it."""

    deployment: PilotDeployment
    read_object: Callable[[str], bytes] = read_gcs_object
    broker_session: BrokerSession | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.deployment, PilotDeployment):
            raise PilotWiringError("deployment_config_required")
        if self.broker_session is not None and _record(self.broker_session) is None:
            raise PilotWiringError("broker_session_forged")

    @property
    def accounts_by_key(self) -> dict[str, str]:
        return {self.deployment.binding.account_key: self.deployment.namespace.account_id}

    def read_document(self, name: str) -> str:
        """Read fresh on every call; the bytes must match the digest pinned in the deployment."""
        digest = dict(self.deployment.document_digests).get(name) if isinstance(name, str) else None
        if name not in APPROVED_DOCUMENTS or digest is None:
            raise PilotWiringError("document_not_allowed")
        try:
            data = self.read_object(self.deployment.approval_prefix + name)
        except Exception:  # noqa: BLE001 - any read failure is a refusal
            raise PilotWiringError("document_unreadable") from None
        if not isinstance(data, bytes) or not hmac.compare_digest(hashlib.sha256(data).hexdigest(), digest):
            raise PilotWiringError("document_digest_mismatch")
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            raise PilotWiringError("document_digest_mismatch") from None

    def load_config(self, now: datetime) -> PilotRuntimeConfig:
        deployment = self.deployment
        return load_pilot_config(
            read_approved_document=self.read_document, binding=deployment.binding,
            accounts_by_key=self.accounts_by_key, ib_gateway_mode=deployment.mode,
            target_id=deployment.target_id, risk_tier=deployment.risk_tier,
            approval_id=deployment.approval_id, spec=load_v2_policy(), now=now,
        )

    def signals(self, now: Callable[[], datetime]) -> PilotSignals:
        d = self.deployment
        if not d.registration_sha256:
            raise PilotWiringError("registration_pin_required")
        limits = self.load_config(now()).limits
        return PilotSignals(d.namespace.signal_state, d.registration_sha256, d.risk_tier, limits.substitution_table, now)

    def status_inputs(self, now: Callable[[], datetime], environ: Mapping[str, str] | None = None) -> PilotStatusInputs:
        return status_inputs(self, now, os.environ if environ is None else environ)

    def read_halt(self) -> object | None:
        return load_halt_marker(self.deployment.halt_marker_uri)

    def _connection(self) -> _ConnectionRecord:
        broker = self.broker_session
        if broker is None:
            raise PilotWiringError("broker_not_bound")
        record = _record(broker)
        if record is None:
            raise PilotWiringError("broker_session_forged")
        return record

    def broker(self) -> Any:
        """Return the exact adapter measured by read_identity."""
        return self._connection().ib

    def read_identity(self) -> PaperIdentity:
        """Derived from the connection and the environment; configuration cannot self-report it."""
        deployment, record = self.deployment, self._connection()
        port = getattr(getattr(record.ib, "client", None), "port", None)
        if isinstance(port, bool) or not isinstance(port, int) or port != record.requested_port:
            raise PilotWiringError("identity_port_invalid")
        measured = "paper" if port in PAPER_PORTS else "live"
        if measured != deployment.mode:
            raise PilotWiringError("identity_port_mode_mismatch")
        token = bool(os.environ.get(CONTROL_TOKEN_ENV))
        if deployment.mode == "paper" and token:
            raise PilotWiringError("live_credential_mounted")
        try:
            managed = list(record.ib.managedAccounts())
        except Exception:  # noqa: BLE001
            raise PilotWiringError("identity_unavailable") from None
        if managed != [deployment.namespace.account_id] or managed != list(self.accounts_by_key.values()):
            raise PilotWiringError("identity_account_mismatch")
        return PaperIdentity(
            deployment.namespace, deployment.binding.account_key, deployment.target_id, measured,
            deployment.mode, token, measured == "live" and record.readonly is False, record.ib,
        )
