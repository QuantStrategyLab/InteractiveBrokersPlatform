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
import logging
import os
import re
from time import perf_counter
from types import MappingProxyType
from typing import Any, NamedTuple
import weakref

from quant_platform_kit.common.execution_state import submission_binding_digest
from quant_platform_kit.common.observability_contracts import build_broker_heartbeat_observation
from quant_platform_kit.risk.v2_policy import load_v2_policy

from .v2_paper_autonomous_route import vps_probe_heartbeat
from .v2_paper_execute_route import PAPER_PORTS, load_halt_marker
from .v2_pilot_config import PilotRuntimeConfig, load_pilot_config
from .v2_pilot_rehearsal import PaperIdentity
from .v2_pilot_signals import PilotSignals
from .v2_pilot_status import PilotStatusInputs, status_inputs
from .v2_pilot_storage import storage_client
from .v2_pilot_wiring_config import APPROVED_DOCUMENTS, PilotDeployment, PilotWiringError

CONTROL_TOKEN_ENV = "RUNTIME_CONTROL_CONFIG_READ_TOKEN"


class _ConnectionRecord(NamedTuple):
    """Facts captured inside ``connect_broker`` at connect time.

    A tuple has no instance ``__dict__`` and rejects ``object.__setattr__``,
    so a registered record cannot be rewritten in place.
    """

    ib: Any
    requested_port: int
    connection_digest: str
    readonly: bool
    vps: Mapping[str, object]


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


def require_client_id(client_id: int) -> None:
    # ib_insync requests automatic order binding for client zero even in readonly mode.
    if type(client_id) is not int or client_id <= 0:
        raise PilotWiringError("broker_client_id_invalid")


# Cover every account format accepted by the pilot, including accounts
# returned by the Gateway before the configured identity has been checked.
_ACCOUNT_NUMBER = re.compile(r"(?:DU[A-Z]?|[UFI])[0-9]+", re.IGNORECASE)


def _redact_accounts(record: logging.LogRecord) -> bool:
    record.msg = _ACCOUNT_NUMBER.sub("<account-id>", record.getMessage())
    record.args = ()
    if record.exc_info:
        record.exc_text = logging.Formatter().formatException(record.exc_info)
        record.exc_info = None
    if record.exc_text:
        record.exc_text = _ACCOUNT_NUMBER.sub("<account-id>", record.exc_text)
    if record.stack_info:
        record.stack_info = _ACCOUNT_NUMBER.sub("<account-id>", record.stack_info)
    return True


def _protect_connection_logs() -> None:
    # Parent logger filters do not run for propagated records. addFilter
    # installs the same callable only once, including across reconnects.
    for name in (
        "ib_insync", "ib_insync.ib", "ib_insync.client", "ib_insync.wrapper", "ib_insync.Decoder",
        "ib_insync.flexreport", "ib_insync.IBC", "ib_insync.Watchdog", "quant_platform_kit.ibkr.connection",
    ):
        logging.getLogger(name).addFilter(_redact_accounts)


def connect_broker(
    connector: Callable[..., Any], *, host: str, port: int, client_id: int, timeout: int, readonly: bool,
) -> BrokerSession:
    require_client_id(client_id)
    _protect_connection_logs()
    started = perf_counter()
    ib = connector(host, port, client_id, timeout=timeout, readonly=readonly)
    ib.RequestTimeout = timeout
    session = BrokerSession(_ISSUE_TOKEN)
    digest = submission_binding_digest(dict(host=host, port=port, client_id=client_id))
    _ISSUED[session] = _ConnectionRecord(ib, port, digest, readonly, MappingProxyType(vps_probe_heartbeat(started)))
    return session


def read_gcs_object(uri: str) -> bytes:
    bucket, _, blob = uri.removeprefix("gs://").partition("/")
    return storage_client().bucket(bucket).blob(blob).download_as_bytes()


@dataclass(frozen=True, repr=False)
class PilotWiring:
    """Bind pinned deployment inputs to a measured Gateway connection."""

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
        """Deployment pins cover bytes. QPK verifies the archived cap by canonical digest."""
        if isinstance(name, str) and re.fullmatch(r"pilot-live-cap[.]v1[.][0-9a-f]{64}[.]json", name):
            return self.read_object(self.deployment.approval_prefix + name).decode("utf-8")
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
        return PilotSignals(d.namespace.signal_state, d.registration_sha256, d.risk_tier,
                            limits.substitution_table, now, trend_off=d.trend_off)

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

    def gateway_heartbeat(self, now: Callable[[], datetime]) -> dict[str, object]:
        ib: Any = self.read_identity().broker
        started = perf_counter()
        try:
            stamp = ib.reqCurrentTime()
            if not isinstance(stamp, datetime) or stamp.utcoffset() is None:
                raise ValueError
        except Exception:
            return build_broker_heartbeat_observation("ibkr_gateway", "failed", now())
        return build_broker_heartbeat_observation("ibkr_gateway", "ok", stamp, (perf_counter() - started) * 1000)

    def read_vps_probe(self) -> dict[str, object]:
        return dict(self._connection().vps)

    def observe_broker(self) -> Any:
        if self.deployment.mode != "paper" or self._connection().readonly is not True:
            raise PilotWiringError("readonly_paper_required")
        return self.read_identity().broker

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
