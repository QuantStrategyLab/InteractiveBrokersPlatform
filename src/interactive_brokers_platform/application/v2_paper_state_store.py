"""Private GCS persistence for V2 HWM state and create-only cycle claims."""
from __future__ import annotations
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
import re
from typing import Any, ClassVar
_STATE_SCHEMA, _CLAIM_SCHEMA = "qsl.v2_hwm_state.v1", "qsl.v2_cycle_claim.v1"
_RECEIPT_SCHEMA = "qsl.v2_interrupt_recovery_receipt.v1"
_MAX_BYTES = 16 * 1024
_DATE_RE, _DIGEST_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$"), re.compile(r"^[0-9a-f]{64}$")
_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.-]{0,9}$")
_HTTP_NAMES = {404: "NotFound", 412: "PreconditionFailed"}
_CLAIM_STATUSES = frozenset({"in_flight", "completed", "resolved_by_owner"})
_TERMINAL = frozenset({"completed", "resolved_by_owner"})
_OUTCOMES = frozenset({"acquired", "already_completed", "recovery_required"})
_REASONS = frozenset({
    "v2_state_config_invalid", "v2_state_not_found", "v2_state_corrupt",
    "v2_state_concurrency_conflict", "v2_state_store_unavailable",
})
_POSITIVE_FIELDS = (
    "equity_usd", "governed_hwm_usd", "twr_index", "twr_peak_index",
    "bankroll_twr_index", "bankroll_twr_peak_index",
)


class V2StateStoreError(RuntimeError):
    """Sanitized store failure carrying only a closed reason code."""
    def __init__(self, reason_code: str) -> None:
        if reason_code not in _REASONS:
            raise ValueError("unknown v2 state reason code")
        self.reason_code = reason_code
        super().__init__(reason_code)


def _fail(reason: str) -> None:
    err = V2StateStoreError(reason)
    err.__context__ = None
    raise err from None


def _number(value: object, *, positive: bool = False, signed: bool = False) -> float:
    """Return a finite float or fail closed; bools are never numbers."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail("v2_state_config_invalid")
    number: float | None = None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        number = None
    if number is None or not math.isfinite(number) or (number <= 0.0 if positive else number < 0.0 and not signed):
        _fail("v2_state_config_invalid")
    return number


def _count(value: object) -> int:
    if type(value) is not int or value < 0:
        _fail("v2_state_config_invalid")
    return value


def _req_date(value: object) -> str:
    valid = False
    if isinstance(value, str) and _DATE_RE.fullmatch(value):
        try:
            date.fromisoformat(value)
            valid = True
        except ValueError:
            valid = False
    if not valid:
        _fail("v2_state_config_invalid")
    return value  # type: ignore[return-value]


def _is_utc_iso(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return moment.tzinfo is not None and moment.utcoffset() == timedelta(0)


def _utc_stamp(now: Callable[[], datetime]) -> str:
    moment: object = None
    try:
        moment = now()
    except Exception:  # noqa: BLE001 - clock failures are configuration failures
        moment = None
    if not isinstance(moment, datetime) or moment.tzinfo is None or moment.utcoffset() is None:
        _fail("v2_state_config_invalid")
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_gcs_uri(uri: object) -> tuple[str, str]:
    """Return ``(bucket, object)`` for a strict ``gs://<bucket>/<object>`` URI."""
    if (not isinstance(uri, str) or not uri.startswith("gs://") or any(c.isspace() for c in uri)
            or any(token in uri for token in ("?", "#", "\\", ".."))):
        _fail("v2_state_config_invalid")
    bucket, separator, object_name = uri[len("gs://"):].partition("/")
    if (not separator or not bucket or not object_name or bucket == "."
            or object_name.startswith("/") or object_name.endswith("/")):
        _fail("v2_state_config_invalid")
    return bucket, object_name


def _is_http_status(exc: BaseException, status: int) -> bool:
    """Match only the exact HTTP exception name and, when present, its status code."""
    name = _HTTP_NAMES.get(status)
    if name is None or type(exc).__name__ != name:
        return False
    code, response = getattr(exc, "code", None), getattr(exc, "response", None)
    if callable(code):
        code = code()
    response_code = getattr(response, "status_code", None)
    return (code is None or code == status) and (response_code is None or response_code == status)


def _map_store_error(exc: BaseException, *, missing: str) -> str:
    if _is_http_status(exc, 404):
        return missing
    if _is_http_status(exc, 412):
        return "v2_state_concurrency_conflict"
    return "v2_state_store_unavailable"


def _default_client_factory() -> Any:
    from google.cloud import storage
    return storage.Client()


def _make_bucket(name: str, factory: Callable[[], Any] | None) -> Any:
    failed = False
    try:
        return (factory or _default_client_factory)().bucket(name)
    except Exception:  # noqa: BLE001 - credential and transport failures are unavailable
        failed = True
    if failed:
        _fail("v2_state_store_unavailable")


def _blob_for(bucket: Any, object_name: str) -> Any:
    failed = False
    try:
        return bucket.blob(object_name)
    except Exception:  # noqa: BLE001 - client transport failures are unavailable
        failed = True
    if failed:
        _fail("v2_state_store_unavailable")


def _generation(blob: Any) -> int:
    raw = getattr(blob, "generation", None)
    value = -1
    if not isinstance(raw, bool):
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = -1
    if value < 0:
        _fail("v2_state_store_unavailable")
    return value


def _read_post_upload_generation(blob: Any) -> int:
    if getattr(blob, "generation", None) is None:
        blob.reload()
    return _generation(blob)


def _download(blob: Any, *, missing: str) -> tuple[bytes, int]:
    reason: str | None = None
    try:
        blob.reload()
        generation = _generation(blob)
        body = blob.download_as_bytes(if_generation_match=generation)
        return body, generation
    except V2StateStoreError:
        raise
    except Exception as exc:  # noqa: BLE001 - every transport failure is sanitized
        reason = _map_store_error(exc, missing=missing)
    _fail(reason or "v2_state_store_unavailable")


def _upload(blob: Any, body: bytes, *, generation: int, missing: str) -> int:
    reason: str | None = None
    try:
        blob.upload_from_string(body, if_generation_match=generation)
        return _read_post_upload_generation(blob)
    except V2StateStoreError:
        raise
    except Exception as exc:  # noqa: BLE001 - every transport failure is sanitized
        reason = _map_store_error(exc, missing=missing)
    _fail(reason or "v2_state_store_unavailable")


def _to_bytes(model: Any, schema: str) -> bytes:
    body: bytes | None = None
    try:
        body = json.dumps({**asdict(model), "schema_version": schema}, sort_keys=True,
                          allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError):
        body = None
    if body is None or len(body) > _MAX_BYTES:
        _fail("v2_state_config_invalid")
    return body


def _from_bytes(cls: Any, schema: str, body: object) -> Any:
    if not isinstance(body, (bytes, bytearray)) or len(body) > _MAX_BYTES:
        _fail("v2_state_corrupt")
    payload: object = None
    try:
        payload = json.loads(bytes(body).decode("utf-8"))
    except (UnicodeDecodeError, TypeError, ValueError):
        payload = None
    if not isinstance(payload, dict) or payload.pop("schema_version", None) != schema:
        _fail("v2_state_corrupt")
    result: Any = None
    try:
        result = cls(**payload)
    except (V2StateStoreError, TypeError, ValueError):
        result = None
    if result is None:
        _fail("v2_state_corrupt")
    return result


@dataclass(frozen=True, slots=True)
class V2PersistedState:
    schema_version: ClassVar[str] = _STATE_SCHEMA
    equity_usd: float
    governed_hwm_usd: float
    cumulative_net_deposits_usd: float
    external_reserve_h_usd: float = 0.0
    underwater_sessions: int = 0
    twr_index: float = 1.0
    twr_peak_index: float = 1.0
    bankroll_twr_index: float = 1.0
    bankroll_twr_peak_index: float = 1.0
    prior_regime_risk_on: bool = True
    last_signal_date: str | None = None
    updated_at: str | None = None

    def __post_init__(self) -> None:
        for name in _POSITIVE_FIELDS:
            object.__setattr__(self, name, _number(getattr(self, name), positive=True))
        object.__setattr__(self, "cumulative_net_deposits_usd",
                           _number(self.cumulative_net_deposits_usd, positive=False))
        if _number(self.external_reserve_h_usd) != 0.0:
            _fail("v2_state_config_invalid")
        object.__setattr__(self, "external_reserve_h_usd", 0.0)
        object.__setattr__(self, "underwater_sessions", _count(self.underwater_sessions))
        if not isinstance(self.prior_regime_risk_on, bool):
            _fail("v2_state_config_invalid")
        if self.last_signal_date is not None:
            _req_date(self.last_signal_date)
        if self.updated_at is not None and not _is_utc_iso(self.updated_at):
            _fail("v2_state_config_invalid")

    def to_json_bytes(self) -> bytes:
        return _to_bytes(self, _STATE_SCHEMA)

    @classmethod
    def from_json_bytes(cls, body: object) -> V2PersistedState:
        return _from_bytes(cls, _STATE_SCHEMA, body)


def apply_capital_flow(
    state: V2PersistedState, *, external_deposit_usd: float = 0.0,
    external_withdrawal_usd: float = 0.0, internal_transfers: Sequence[float] = (),
) -> V2PersistedState:
    """Apply external flows and require internal transfers to net to zero."""
    if not isinstance(state, V2PersistedState):
        _fail("v2_state_config_invalid")
    deposit, withdrawal = _number(external_deposit_usd), _number(external_withdrawal_usd)
    if isinstance(internal_transfers, (str, bytes)) or not isinstance(internal_transfers, Sequence):
        _fail("v2_state_config_invalid")
    transfers = tuple(_number(item, signed=True) for item in internal_transfers)
    if abs(math.fsum(transfers)) > 1e-6 or withdrawal >= state.equity_usd:
        _fail("v2_state_config_invalid")
    if deposit == 0.0 and withdrawal == 0.0:
        return state
    equity, hwm = state.equity_usd, state.governed_hwm_usd
    if withdrawal > 0.0:
        after_withdrawal = equity - withdrawal
        hwm = hwm * (after_withdrawal / equity)
        equity = after_withdrawal
    if deposit > 0.0:
        equity += deposit
        hwm += deposit
    return replace(state, equity_usd=equity, governed_hwm_usd=hwm,
                   cumulative_net_deposits_usd=max(0.0, state.cumulative_net_deposits_usd - withdrawal + deposit))


class GcsV2HwmStateStore:
    """Optimistic-locking JSON state at one private GCS object."""
    def __init__(self, uri: str, client_factory: Callable[[], Any] | None = None) -> None:
        self._bucket_name, self._object_name = parse_gcs_uri(uri)
        self._bucket = _make_bucket(self._bucket_name, client_factory)

    def _blob(self) -> Any:
        return _blob_for(self._bucket, self._object_name)

    def load(self) -> tuple[V2PersistedState, int]:
        body, generation = _download(self._blob(), missing="v2_state_not_found")
        return V2PersistedState.from_json_bytes(body), generation

    def save_optimistic(self, state: V2PersistedState, *, if_generation_match: int) -> int:
        if not isinstance(state, V2PersistedState):
            _fail("v2_state_config_invalid")
        return _upload(self._blob(), state.to_json_bytes(), generation=_count(if_generation_match),
                       missing="v2_state_not_found")

    def load_or_bootstrap(self, *, frozen_nav_usd: float,
                          allow_bootstrap: bool = False) -> tuple[V2PersistedState, int]:
        if not isinstance(allow_bootstrap, bool):
            _fail("v2_state_config_invalid")
        try:
            return self.load()
        except V2StateStoreError as exc:
            if exc.reason_code != "v2_state_not_found" or not allow_bootstrap:
                raise
        nav = _number(frozen_nav_usd, positive=True)
        return V2PersistedState(equity_usd=nav, governed_hwm_usd=nav, cumulative_net_deposits_usd=nav), 0


@dataclass(frozen=True, slots=True)
class V2CycleClaim:
    schema_version: ClassVar[str] = _CLAIM_SCHEMA
    signal_date: str
    status: str
    intent_digest: str
    planned_orders_count: int
    created_at: str
    updated_at: str
    orders_placed: int = 0

    def __post_init__(self) -> None:
        _req_date(self.signal_date)
        if self.status not in _CLAIM_STATUSES:
            _fail("v2_state_config_invalid")
        if not isinstance(self.intent_digest, str) or not _DIGEST_RE.fullmatch(self.intent_digest):
            _fail("v2_state_config_invalid")
        planned = _count(self.planned_orders_count)
        placed = _count(self.orders_placed)
        if placed > planned:
            _fail("v2_state_config_invalid")
        object.__setattr__(self, "planned_orders_count", planned)
        object.__setattr__(self, "orders_placed", placed)
        if not _is_utc_iso(self.created_at) or not _is_utc_iso(self.updated_at):
            _fail("v2_state_config_invalid")

    def to_json_bytes(self) -> bytes:
        return _to_bytes(self, _CLAIM_SCHEMA)

    @classmethod
    def from_json_bytes(cls, body: object) -> V2CycleClaim:
        return _from_bytes(cls, _CLAIM_SCHEMA, body)


@dataclass(frozen=True, slots=True)
class ClaimAcquisitionResult:
    outcome: str
    claim: V2CycleClaim
    generation: int

    def __post_init__(self) -> None:
        if self.outcome not in _OUTCOMES or not isinstance(self.claim, V2CycleClaim):
            _fail("v2_state_config_invalid")
        object.__setattr__(self, "generation", _count(self.generation))


def compute_intents_digest(intents: Sequence[Mapping[str, Any]]) -> str:
    """Hash the canonical sorted order tuple multiset of planned intents."""
    if isinstance(intents, (str, bytes)) or not isinstance(intents, Sequence):
        _fail("v2_state_config_invalid")
    records: list[list[Any]] = []
    for intent in intents:
        if not isinstance(intent, Mapping):
            _fail("v2_state_config_invalid")
        keys = ("symbol", "side", "quantity", "order_type", "limit_price")
        if any(k not in intent for k in keys):
            _fail("v2_state_config_invalid")
        symbol, side = intent["symbol"], intent["side"]
        quantity, order_type, limit_price = intent["quantity"], intent["order_type"], intent["limit_price"]
        if not all(isinstance(item, str) and item for item in (symbol, side, order_type)):
            _fail("v2_state_config_invalid")
        records.append([symbol, side, _number(quantity, positive=True), order_type,
                        None if limit_price is None else _number(limit_price)])
    records.sort(key=lambda r: (r[0], r[1], r[2], r[3], -1.0 if r[4] is None else r[4]))
    canonical = json.dumps(records, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class GcsV2CycleClaimStore:
    """Create-only claims at ``<prefix>/claims/<signal_date>.json``."""
    def __init__(self, prefix_uri: str, client_factory: Callable[[], Any] | None = None) -> None:
        self._bucket_name, prefix = parse_gcs_uri(prefix_uri)
        self._claims_prefix = f"{prefix.rstrip('/')}/claims"
        self._bucket = _make_bucket(self._bucket_name, client_factory)

    def _blob(self, signal_date: str) -> Any:
        return _blob_for(self._bucket, f"{self._claims_prefix}/{_req_date(signal_date)}.json")

    def has_prior_claim(self, signal_date: str) -> bool:
        prefix = f"{self._claims_prefix}/"
        earlier = self._bucket.list_blobs(
            prefix=prefix, end_offset=f"{prefix}{_req_date(signal_date)}.json", max_results=1,
        )
        return next(iter(earlier), None) is not None

    def load_claim(self, signal_date: str) -> tuple[V2CycleClaim, int]:
        expected = _req_date(signal_date)
        body, generation = _download(self._blob(expected), missing="v2_state_not_found")
        claim = V2CycleClaim.from_json_bytes(body)
        if claim.signal_date != expected:
            _fail("v2_state_corrupt")
        return claim, generation

    def acquire_claim(self, signal_date: str, *, intent_digest: str, planned_orders_count: int,
                      now: Callable[[], datetime]) -> ClaimAcquisitionResult:
        signal_date = _req_date(signal_date)
        if not isinstance(intent_digest, str) or not _DIGEST_RE.fullmatch(intent_digest):
            _fail("v2_state_config_invalid")
        stamp = _utc_stamp(now)
        claim = V2CycleClaim(signal_date=signal_date, status="in_flight", intent_digest=intent_digest,
                             planned_orders_count=_count(planned_orders_count), created_at=stamp, updated_at=stamp)
        blob = self._blob(signal_date)
        reason: str | None = None
        try:
            blob.upload_from_string(claim.to_json_bytes(), if_generation_match=0)
            return ClaimAcquisitionResult("acquired", claim, _read_post_upload_generation(blob))
        except V2StateStoreError:
            raise
        except Exception as exc:  # noqa: BLE001 - 412 is the create-only race signal
            if not _is_http_status(exc, 412):
                reason = _map_store_error(exc, missing="v2_state_store_unavailable")
        if reason is not None:
            _fail(reason)
        existing, generation = self.load_claim(signal_date)
        outcome = "already_completed" if existing.status in _TERMINAL else "recovery_required"
        return ClaimAcquisitionResult(outcome, existing, generation)

    def mark_completed(self, claim: V2CycleClaim, *, generation: int, orders_placed: int,
                       now: Callable[[], datetime]) -> tuple[V2CycleClaim, int]:
        if not isinstance(claim, V2CycleClaim) or claim.status != "in_flight":
            _fail("v2_state_config_invalid")
        existing_generation = _count(generation)
        if existing_generation <= 0:
            _fail("v2_state_config_invalid")
        completed = replace(claim, status="completed", orders_placed=_count(orders_placed), updated_at=_utc_stamp(now))
        updated_generation = _upload(self._blob(claim.signal_date), completed.to_json_bytes(),
                                     generation=existing_generation, missing="v2_state_not_found")
        return completed, updated_generation


def build_interrupt_recovery_receipt(
    *, claim: V2CycleClaim, broker_open_orders: Sequence[Mapping[str, Any]],
    broker_executions: Sequence[Mapping[str, Any]], broker_positions: Mapping[str, float], settled_cash_usd: float,
) -> dict[str, Any]:
    """Build a redacted owner-review receipt for an interrupted in-flight claim."""
    if not isinstance(claim, V2CycleClaim) or not isinstance(broker_positions, Mapping):
        _fail("v2_state_config_invalid")
    for values in (broker_open_orders, broker_executions):
        if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
            _fail("v2_state_config_invalid")
    symbols = list(broker_positions)
    if any(not isinstance(symbol, str) or not _SYMBOL_RE.fullmatch(symbol) for symbol in symbols):
        _fail("v2_state_config_invalid")
    return {
        "schema": _RECEIPT_SCHEMA, "action_required": "owner_confirm_in_console",
        "duplicate_submission_blocked": True, "signal_date": claim.signal_date,
        "claim_intent_digest": claim.intent_digest, "planned_orders_count": claim.planned_orders_count,
        "broker_open_orders_count": len(broker_open_orders), "broker_executions_count": len(broker_executions),
        "positions_symbols": sorted(symbols), "settled_cash_usd": _number(settled_cash_usd, signed=True),
    }
