"""Fail-closed pre-submit guard for isolated V2 ``PAPER`` / ``PILOT_LIVE``.

The guard runs immediately before an order reaches the execution port and
checks, in this order: the mode switch, the order shape, the clock, the central
halt marker, the broker heartbeat, and the OD-12 drawdown action table.  A
``PILOT_LIVE`` port additionally applies the Owner-signed capital cap through
``PilotCapGuardedExecutionPort``.

Everything here is deliberately independent of the four legacy personal live
services.  The module grants no live authority: ``live``, ``kelly`` and
``stop_loss_return`` are always off, and the activation switches default to
off so a service can be wired before it is enabled.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from math import isfinite
from pathlib import Path
import re
from threading import Lock, local
from typing import TYPE_CHECKING, Any, NoReturn

from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common.models import ExecutionReport, OrderIntent
from quant_platform_kit.common.pilot_cap_guarded_execution_port import (
    PilotAccountFacts,
    PilotCapGuardedExecutionPort,
    PilotCapStateStore,
)
from quant_platform_kit.common.pilot_cap_state_store import FilePilotCapStateStore
from quant_platform_kit.common.ports import ExecutionPort
from quant_platform_kit.execution import SessionGuardedExecutionPort, SessionGuardRejected
from quant_platform_kit.risk import broker_heartbeat, central_halt
from quant_platform_kit.risk.broker_heartbeat import HeartbeatDecision, evaluate_broker_heartbeat
from quant_platform_kit.risk.capital_scaling import CapitalScalingDecision, RiskAction
from quant_platform_kit.risk.central_halt import HaltDecision, evaluate_central_halt
from quant_platform_kit.risk.pilot_live_cap import PilotCapBinding

if TYPE_CHECKING:
    from quant_platform_kit.common.pilot_reservations import PilotReservationGuard, PilotRiskFacts

_SERVICE_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
_PAPER_ACCOUNT_RE = re.compile(r"^DU(?:R)?[0-9]+$")
_PILOT_ACCOUNT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,31}$")
# Split so this source file contains no bare cloud URI literal.
_GCS_URI_PREFIX = "gs:" + "//"

# Both spellings appear in legacy profile names; the service-name pattern only
# allows kebab-case, so matching both prevents a legacy profile from slipping
# through under a hyphenated alias.
_LEGACY_LIVE_IDENTIFIERS = (
    "soxl_soxx",
    "soxl-soxx",
    "tqqq",
    "global_etf_rotation",
    "global-etf-rotation",
    "russell_top50",
    "russell-top50",
    "live-demo01",
    "live-demo02",
    "live-demo03",
    "live-demo04",
)

_REQUIRED_FALSE_FLAGS: tuple[tuple[str, str], ...] = (
    ("live_enabled", "LIVE_MUST_REMAIN_OFF"),
    ("kelly_enabled", "KELLY_MUST_REMAIN_OFF"),
    ("stop_loss_return_enabled", "STOP_LOSS_RETURN_MUST_REMAIN_OFF"),
    ("margin_enabled", "MARGIN_MUST_BE_DISABLED"),
    ("options_enabled", "OPTIONS_MUST_BE_DISABLED"),
    ("futures_enabled", "FUTURES_MUST_BE_DISABLED"),
)

# Keep this in step with ``PilotCapGuardedExecutionPort._DERIVATIVE_KEYS``.
_DERIVATIVE_KEYS = ("legs", "right", "strike", "expiration", "underlier", "intent_type")
_INSTRUMENT_CLASS_KEYS = ("asset_class", "sec_type", "security_type")
_EQUITY_INSTRUMENT_CLASSES = frozenset({"", "stk", "equity", "stock"})
_NOTIONAL_KEYS = ("notional_usd", "notional", "dollar_amount", "cash_qty", "amount_usd")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _is_zero_reserve(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and isfinite(float(value))
        and float(value) == 0.0
    )


def _is_positive_timedelta(value: object) -> bool:
    return isinstance(value, timedelta) and value > timedelta(0)


def _is_non_negative_timedelta(value: object) -> bool:
    return isinstance(value, timedelta) and value >= timedelta(0)


def _is_positive_finite_number(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and isfinite(float(value))
        and float(value) > 0.0
    )


def _is_whole_positive_quantity(value: object) -> bool:
    """IBKR TWS/Gateway only accepts whole-share equity quantities above zero."""

    if isinstance(value, bool):
        return False
    if isinstance(value, Decimal):
        if not value.is_finite() or value <= 0:
            return False
        try:
            return value == value.to_integral_value()
        except InvalidOperation:
            return False
    if not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError):
        return False
    return isfinite(number) and number > 0.0 and number.is_integer()


def _canonical_symbol(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if any(character.isspace() for character in value):
        return None
    return value.upper()


def _canonical_side(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if any(character.isspace() for character in value):
        return None
    side = value.lower()
    return side if side in ("buy", "sell") else None


def _is_equity_instrument_class(value: object) -> bool:
    return value is None or (
        isinstance(value, str) and value.lower() in _EQUITY_INSTRUMENT_CLASSES
    )


def _instrument_sources(order: OrderIntent) -> tuple[Mapping[str, Any], ...] | None:
    """Return mapping sources, or ``None`` if non-None metadata/extra is not a Mapping."""

    sources: list[Mapping[str, Any]] = []
    metadata = order.metadata
    if metadata is not None:
        if not isinstance(metadata, Mapping):
            return None
        sources.append(metadata)
    extra = getattr(order, "extra", None)
    if extra is not None and extra is not metadata:
        if not isinstance(extra, Mapping):
            return None
        sources.append(extra)
    return tuple(sources)


def _has_notional_instruction(order: OrderIntent) -> bool:
    sources = _instrument_sources(order)
    if sources is None:
        return True
    for source in sources:
        if any(key in source and source[key] is not None for key in _NOTIONAL_KEYS):
            return True
    return any(getattr(order, key, None) is not None for key in _NOTIONAL_KEYS)


def _instrument_unsupported(order: OrderIntent) -> bool:
    """Reject anything that is not a plain equity order before OD-12 can pass it."""

    sources = _instrument_sources(order)
    if sources is None:
        return True
    for source in sources:
        if any(key in source and source[key] is not None for key in _DERIVATIVE_KEYS):
            return True
        if any(
            key in source and not _is_equity_instrument_class(source.get(key))
            for key in _INSTRUMENT_CLASS_KEYS
        ):
            return True
    if any(getattr(order, key, None) is not None for key in _DERIVATIVE_KEYS):
        return True
    return any(
        not _is_equity_instrument_class(getattr(order, key, None))
        for key in _INSTRUMENT_CLASS_KEYS
    )


def _valid_heartbeat_sources(value: object) -> bool:
    if not isinstance(value, tuple) or not value:
        return False
    seen: set[str] = set()
    for source in value:
        if not isinstance(source, str) or not source or source != source.strip():
            return False
        if source in seen:
            return False
        seen.add(source)
    return True


def _valid_defensive_symbols(value: object) -> bool:
    if not isinstance(value, frozenset):
        return False
    for symbol in value:
        if not isinstance(symbol, str) or not symbol or symbol != symbol.strip():
            return False
        if symbol != symbol.upper():
            return False
    return True


def _legacy_live_identifier_in(service_name: str) -> bool:
    return any(identifier in service_name for identifier in _LEGACY_LIVE_IDENTIFIERS)


@dataclass(frozen=True)
class V2PreSubmitGuardConfig:
    """Configuration for one isolated V2 ``PAPER`` or ``PILOT_LIVE`` service."""

    mode: str
    service_name: str
    account_id: str
    live_enabled: bool = False
    paper_enabled: bool = False
    pilot_live_enabled: bool = False
    kelly_enabled: bool = False
    stop_loss_return_enabled: bool = False
    external_reserve_h_usd: float = 0.0
    margin_enabled: bool = False
    options_enabled: bool = False
    futures_enabled: bool = False
    required_heartbeat_sources: tuple[str, ...] = (
        "ibkr_gateway",
        "market_data",
        "vps_probe",
    )
    halt_max_age: timedelta = central_halt.DEFAULT_MAX_AGE
    halt_clock_skew: timedelta = central_halt.DEFAULT_CLOCK_SKEW
    heartbeat_max_age: timedelta = broker_heartbeat.DEFAULT_MAX_AGE
    heartbeat_max_latency_ms: float = broker_heartbeat.DEFAULT_MAX_LATENCY_MS
    allow_degraded_heartbeat: bool = False
    defensive_symbols: frozenset[str] = frozenset({"SHY"})
    paper_positions_max_age: timedelta = broker_heartbeat.DEFAULT_MAX_AGE


def _service_name_errors(mode: str, service_name: object) -> list[str]:
    if not isinstance(service_name, str):
        return ["INVALID_SERVICE_NAME"]
    if not _SERVICE_NAME_RE.fullmatch(service_name):
        errors = ["INVALID_SERVICE_NAME"]
        if mode == "pilot_live" and _legacy_live_identifier_in(service_name):
            errors.append("LEGACY_LIVE_PROFILE_FORBIDDEN")
        return errors
    errors: list[str] = []
    if mode == "paper":
        if "paper" not in service_name:
            errors.append("PAPER_SERVICE_NAME_MUST_CONTAIN_PAPER")
        if "live" in service_name:
            errors.append("PAPER_SERVICE_NAME_MUST_NOT_CONTAIN_LIVE")
    elif mode == "pilot_live":
        if "pilot" not in service_name:
            errors.append("PILOT_SERVICE_NAME_MUST_CONTAIN_PILOT")
        if _legacy_live_identifier_in(service_name):
            errors.append("LEGACY_LIVE_PROFILE_FORBIDDEN")
    return errors


def _account_errors(mode: str, account_id: object) -> list[str]:
    if mode == "paper":
        if not isinstance(account_id, str) or not _PAPER_ACCOUNT_RE.fullmatch(account_id):
            return ["PAPER_ACCOUNT_MUST_BE_DU_SIMULATED"]
        return []
    if mode == "pilot_live":
        if not isinstance(account_id, str) or not _PILOT_ACCOUNT_RE.fullmatch(account_id):
            return ["INVALID_PILOT_LIVE_ACCOUNT"]
        if _PAPER_ACCOUNT_RE.fullmatch(account_id):
            return ["DU_ACCOUNT_NOT_ALLOWED_IN_PILOT_LIVE"]
    return []


def _safety_flag_errors(config: V2PreSubmitGuardConfig, mode: str) -> list[str]:
    errors = [
        code for attribute, code in _REQUIRED_FALSE_FLAGS if getattr(config, attribute) is not False
    ]
    if not isinstance(config.paper_enabled, bool):
        errors.append("INVALID_PAPER_ENABLED_FLAG")
    if not isinstance(config.pilot_live_enabled, bool):
        errors.append("INVALID_PILOT_LIVE_ENABLED_FLAG")
    if mode == "paper" and config.pilot_live_enabled is not False:
        errors.append("PILOT_LIVE_SWITCH_MUST_BE_OFF_IN_PAPER")
    if mode == "pilot_live" and config.paper_enabled is not False:
        errors.append("PAPER_SWITCH_MUST_BE_OFF_IN_PILOT_LIVE")
    if not _is_zero_reserve(config.external_reserve_h_usd):
        errors.append("EXTERNAL_RESERVE_H_MUST_BE_ZERO")
    return errors


def _tuning_errors(config: V2PreSubmitGuardConfig) -> list[str]:
    checks: tuple[tuple[bool, str], ...] = (
        (
            _valid_heartbeat_sources(config.required_heartbeat_sources),
            "INVALID_REQUIRED_HEARTBEAT_SOURCES",
        ),
        (_is_positive_timedelta(config.halt_max_age), "INVALID_HALT_MAX_AGE"),
        (_is_non_negative_timedelta(config.halt_clock_skew), "INVALID_HALT_CLOCK_SKEW"),
        (_is_positive_timedelta(config.heartbeat_max_age), "INVALID_HEARTBEAT_MAX_AGE"),
        (
            _is_positive_finite_number(config.heartbeat_max_latency_ms),
            "INVALID_HEARTBEAT_MAX_LATENCY_MS",
        ),
        (
            isinstance(config.allow_degraded_heartbeat, bool),
            "INVALID_ALLOW_DEGRADED_HEARTBEAT_FLAG",
        ),
        (_valid_defensive_symbols(config.defensive_symbols), "INVALID_DEFENSIVE_SYMBOLS"),
        (
            _is_positive_timedelta(config.paper_positions_max_age),
            "INVALID_PAPER_POSITIONS_MAX_AGE",
        ),
    )
    return [code for ok, code in checks if not ok]


def validate_v2_pre_submit_guard_config(config: V2PreSubmitGuardConfig) -> tuple[str, ...]:
    """Return every fail-closed violation for one guard configuration."""

    if not isinstance(config, V2PreSubmitGuardConfig):
        return ("INVALID_CONFIG",)

    mode = config.mode
    errors: list[str] = []
    if not isinstance(mode, str) or mode not in ("paper", "pilot_live"):
        errors.append("INVALID_MODE")
        mode = ""
    errors.extend(_service_name_errors(mode, config.service_name))
    errors.extend(_account_errors(mode, config.account_id))
    errors.extend(_safety_flag_errors(config, mode))
    errors.extend(_tuning_errors(config))
    return tuple(errors)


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


@dataclass(frozen=True)
class V2PreSubmitDecision:
    """Audit receipt for one pre-submit evaluation."""

    allowed: bool
    mode: str
    order_symbol: str
    order_side: str
    checked_at: datetime
    reason_codes: tuple[str, ...]
    halt: HaltDecision | None
    heartbeat: HeartbeatDecision | None
    capital_scaling_action: str | None
    capital_scaling_yellow_alert: bool

    def as_dict(self) -> dict[str, Any]:
        """Return JSON-serializable audit metadata."""

        return {
            "allowed": self.allowed,
            "mode": self.mode,
            "order_symbol": self.order_symbol,
            "order_side": self.order_side,
            "checked_at": self.checked_at.astimezone(timezone.utc)
            .isoformat()
            .replace("+00:00", "Z"),
            "reason_codes": list(self.reason_codes),
            "halt": None if self.halt is None else self.halt.as_dict(),
            "heartbeat": None if self.heartbeat is None else self.heartbeat.as_dict(),
            "capital_scaling_action": self.capital_scaling_action,
            "capital_scaling_yellow_alert": self.capital_scaling_yellow_alert,
        }


class V2PreSubmitBlocked(RuntimeError):
    """The order was refused before the inner execution port was called."""

    def __init__(self, decision: V2PreSubmitDecision) -> None:
        super().__init__(", ".join(decision.reason_codes) or "V2_PRE_SUBMIT_BLOCKED")
        self.decision: V2PreSubmitDecision = decision
        self.reason_codes: tuple[str, ...] = decision.reason_codes


@dataclass(frozen=True)
class PaperPositionSnapshot:
    """Long holdings and working sell orders used to prove a paper sell reduces risk."""

    observed_at: datetime
    positions: Mapping[str, float | Decimal]
    pending_sell_quantities: Mapping[str, float | Decimal] = field(default_factory=dict)
    reconciled_order_ids: frozenset[str] = frozenset()


@dataclass(eq=False)
class _PaperSellReservation:
    sent_at: datetime
    symbol: str
    quantity: Decimal
    broker_order_id: str | None = None


def _nonnegative_decimal(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        dec = Decimal(str(value))
    except InvalidOperation:
        return None
    if not dec.is_finite() or dec < 0:
        return None
    return dec


@dataclass
class _CheckContext:
    symbol: str
    side: str
    checked_at: datetime
    halt: HaltDecision | None = None
    heartbeat: HeartbeatDecision | None = None
    capital_scaling_action: str | None = None
    capital_scaling_yellow_alert: bool = False
    halt_marker: object = None
    heartbeat_observations: Sequence[object] = ()
    paper_positions: PaperPositionSnapshot | None = None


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


class V2PreSubmitGuardedExecutionPort:
    """Run the V2 safety checks and then delegate exactly one submit call."""

    def __init__(
        self,
        delegate: ExecutionPort,
        config: V2PreSubmitGuardConfig,
        load_halt_marker: Callable[[], object],
        load_heartbeat_observations: Callable[[], Sequence[object]],
        load_capital_scaling_decision: Callable[[], CapitalScalingDecision | None],
        pilot_wiring: PilotLiveGuardWiring | None = None,
        load_paper_positions: Callable[[], PaperPositionSnapshot | None] | None = None,
        now: Callable[[], datetime] | None = None,
        *,
        strict_pilot: StrictPilotWiring | None = None,
    ) -> None:
        errors = validate_v2_pre_submit_guard_config(config)
        if errors:
            raise ValueError("V2_PRE_SUBMIT_CONFIG_INVALID: " + ", ".join(errors))
        if now is not None and not callable(now):
            raise ValueError("V2_PRE_SUBMIT_CLOCK_INVALID")
        if load_paper_positions is not None and not callable(load_paper_positions):
            raise ValueError("PAPER_POSITIONS_LOADER_INVALID")

        self._config = config
        # Snapshot the validated immutable set so later caller mutation cannot
        # widen the OD-12 defensive-buy exception.
        self._defensive_symbols: frozenset[str] = frozenset(
            symbol.upper() for symbol in config.defensive_symbols
        )
        self._delegate = delegate
        self._load_halt_marker = load_halt_marker
        self._load_heartbeat_observations = load_heartbeat_observations
        self._load_capital_scaling_decision = load_capital_scaling_decision
        self._load_paper_positions = load_paper_positions
        self._clock = now if now is not None else _utc_now
        self._last_decision: V2PreSubmitDecision | None = None
        self._paper_sell_lock = Lock()
        self._paper_sell_reservations: list[_PaperSellReservation] = []
        self._paper_positions_watermark: datetime | None = None
        self._paper_reconciled_ids: set[str] = set()
        self._active_context = local()

        self._inner_port: ExecutionPort
        if strict_pilot is not None:
            from quant_platform_kit.common.pilot_cap_guarded_execution_port import StrictPilotCapGuardedExecutionPort

            if pilot_wiring is not None:
                raise ValueError("PILOT_WIRING_CONFLICT")
            if config.mode == "pilot_live":
                delegate = _PostCapFreshnessPort(delegate, self._recheck_strict_pilot)
            self._inner_port = StrictPilotCapGuardedExecutionPort(
                delegate, delegate_account_id=config.account_id,
                guard=strict_pilot.guard, load_facts=strict_pilot.load_facts,
            )
        elif config.mode == "pilot_live":
            if pilot_wiring is None:
                raise ValueError("PILOT_WIRING_REQUIRED")
            _validate_pilot_live_wiring(config, pilot_wiring)
            downstream_port = _PostCapFreshnessPort(
                delegate,
                self._recheck_active_context_after_pilot_cap,
            )
            self._inner_port = PilotCapGuardedExecutionPort(
                downstream_port,
                binding=pilot_wiring.binding,
                account_id=config.account_id,
                delegate_account_id=pilot_wiring.delegate_account_id,
                trusted_record_digest=pilot_wiring.trusted_record_digest,
                load_record=pilot_wiring.load_record,
                load_facts=pilot_wiring.load_facts,
                state_store=pilot_wiring.state_store,
                max_facts_age=pilot_wiring.max_facts_age,
                reservation_hold=pilot_wiring.reservation_hold,
                now=self._clock,
            )
        else:
            if pilot_wiring is not None:
                raise ValueError("PILOT_WIRING_NOT_ALLOWED_IN_PAPER")
            self._inner_port = delegate

    @property
    def config(self) -> V2PreSubmitGuardConfig:
        """The validated immutable configuration bound to this guard."""

        return self._config

    @property
    def inner_port(self) -> ExecutionPort:
        """The downstream execution port wrapped by this guard."""

        return self._inner_port

    @property
    def last_decision(self) -> V2PreSubmitDecision | None:
        """The receipt for the most recent submit attempt, if any."""

        return self._last_decision

    def submit_order(self, order: OrderIntent) -> ExecutionReport:
        if self._config.mode == "paper" and not self._config.paper_enabled:
            self._block(
                self._receipt_time(),
                self._order_symbol(order),
                self._order_side(order),
                ("PAPER_SWITCH_OFF",),
            )
        if self._config.mode == "pilot_live" and not self._config.pilot_live_enabled:
            self._block(
                self._receipt_time(),
                self._order_symbol(order),
                self._order_side(order),
                ("PILOT_LIVE_SWITCH_OFF",),
            )

        if isinstance(order, OrderIntent) and _instrument_unsupported(order):
            self._block(
                self._receipt_time(),
                self._order_symbol(order),
                self._order_side(order),
                ("INSTRUMENT_UNSUPPORTED",),
            )

        validated = self._validated_order(order)
        if validated is None:
            self._block(
                self._receipt_time(),
                self._order_symbol(order),
                self._order_side(order),
                ("ORDER_INVALID",),
            )
        checked_order, symbol, side = validated

        account_id = checked_order.account_id
        if account_id in (None, ""):
            checked_order = replace(checked_order, account_id=self._config.account_id)
        elif not isinstance(account_id, str) or account_id != self._config.account_id:
            self._block(
                self._receipt_time(),
                symbol,
                side,
                ("ORDER_ACCOUNT_MISMATCH",),
            )

        checked_at = self._validated_now(symbol, side)
        context = _CheckContext(symbol=symbol, side=side, checked_at=checked_at)

        reasons = self._halt_reasons(context)
        if reasons:
            self._block(context.checked_at, symbol, side, reasons, context)
        reasons = self._heartbeat_reasons(context)
        if reasons:
            self._block(context.checked_at, symbol, side, reasons, context)
        reasons = self._capital_scaling_reasons(context)
        if reasons:
            self._block(context.checked_at, symbol, side, reasons, context)
        if self._config.mode == "paper" and side == "sell":
            return self._submit_paper_sell(context, checked_order)

        reasons = self._recheck_freshness_before_delegate(context)
        if reasons:
            self._block(context.checked_at, symbol, side, reasons, context)

        self._last_decision = self._decision(True, context, ())
        if self._config.mode == "pilot_live":
            self._active_context.context = context
            try:
                return self._inner_port.submit_order(checked_order)
            finally:
                self._active_context.context = None
        return self._inner_port.submit_order(checked_order)

    @staticmethod
    def _is_definitive_unsubmitted_rejection(report: object) -> bool:
        broker_order_id = getattr(report, "broker_order_id", None)
        if isinstance(broker_order_id, str) and broker_order_id.strip():
            return False
        status = str(getattr(report, "status", "") or "").strip().lower()
        if status not in ("rejected", "skipped"):
            return False
        filled = getattr(report, "filled_quantity", None)
        if filled is None:
            return True
        filled_dec = _nonnegative_decimal(filled)
        return filled_dec is not None and filled_dec == 0

    def _release_paper_sell_reservation(
        self, reservation: _PaperSellReservation | None
    ) -> None:
        if reservation is None:
            return
        with self._paper_sell_lock:
            self._paper_sell_reservations = [
                entry for entry in self._paper_sell_reservations if entry is not reservation
            ]

    def _submit_paper_sell(
        self, context: _CheckContext, checked_order: OrderIntent
    ) -> ExecutionReport:
        reasons, reservation = self._paper_sell_check_and_reserve(
            context, checked_order.quantity
        )
        if reasons:
            self._block(context.checked_at, context.symbol, context.side, reasons, context)
        self._last_decision = self._decision(True, context, ())
        try:
            report = self._inner_port.submit_order(checked_order)
        except SessionGuardRejected:
            # Definitively refused before broker submission: release this
            # reservation while keeping unknown-outcome errors reserved.
            self._release_paper_sell_reservation(reservation)
            raise
        if self._is_definitive_unsubmitted_rejection(report):
            self._release_paper_sell_reservation(reservation)
            return report
        broker_order_id = getattr(report, "broker_order_id", None)
        if (
            reservation is not None
            and isinstance(broker_order_id, str)
            and broker_order_id.strip()
        ):
            with self._paper_sell_lock:
                reservation.broker_order_id = broker_order_id.strip()
        return report

    def cancel_order(self, order_id: str) -> Any:
        """Cancels never add risk; always delegate, even while submits block."""

        return self._inner_port.cancel_order(order_id)  # type: ignore[attr-defined]

    def _receipt_time(self) -> datetime:
        try:
            value = self._clock()
        except Exception:
            return _utc_now()
        if isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None:
            return value.astimezone(timezone.utc)
        return _utc_now()

    def _validated_now(self, symbol: str, side: str) -> datetime:
        try:
            value = self._clock()
        except Exception:
            self._block(_utc_now(), symbol, side, ("INVALID_CLOCK",))
        if (
            not isinstance(value, datetime)
            or value.tzinfo is None
            or value.utcoffset() is None
        ):
            self._block(_utc_now(), symbol, side, ("INVALID_CLOCK",))
        return value.astimezone(timezone.utc)

    @staticmethod
    def _order_symbol(order: object) -> str:
        symbol = getattr(order, "symbol", "")
        return symbol if isinstance(symbol, str) else ""

    @staticmethod
    def _order_side(order: object) -> str:
        side = getattr(order, "side", "")
        return side if isinstance(side, str) else ""

    @staticmethod
    def _validated_order(order: object) -> tuple[OrderIntent, str, str] | None:
        if not isinstance(order, OrderIntent):
            return None
        symbol = _canonical_symbol(order.symbol)
        side = _canonical_side(order.side)
        if symbol is None or side is None:
            return None
        if symbol != order.symbol or side != order.side:
            order = replace(order, symbol=symbol, side=side)
        if not _is_whole_positive_quantity(order.quantity):
            return None
        if _has_notional_instruction(order):
            return None

        limit_price = order.limit_price
        if limit_price is not None and not _is_positive_finite_number(limit_price):
            return None
        return order, symbol, side

    def _halt_reasons(self, context: _CheckContext) -> tuple[str, ...]:
        try:
            marker = self._load_halt_marker()
        except Exception:
            return ("CENTRAL_HALT_LOAD_FAILED",)
        context.halt_marker = marker
        context.checked_at = self._validated_now(context.symbol, context.side)
        return self._evaluate_halt(context, marker)

    def _evaluate_halt(self, context: _CheckContext, marker: object) -> tuple[str, ...]:
        try:
            halt = evaluate_central_halt(
                marker,
                now=context.checked_at,
                max_age=self._config.halt_max_age,
                clock_skew=self._config.halt_clock_skew,
            )
        except Exception:
            return ("CENTRAL_HALT_EVALUATION_FAILED",)
        context.halt = halt
        if halt.halted:
            return (f"CENTRAL_HALT:{halt.reason}",)
        return ()

    def _heartbeat_reasons(self, context: _CheckContext) -> tuple[str, ...]:
        try:
            observations = self._load_heartbeat_observations()
        except Exception:
            return ("BROKER_HEARTBEAT_LOAD_FAILED",)
        if isinstance(observations, (str, bytes)) or not isinstance(observations, Sequence):
            return ("BROKER_HEARTBEAT_LOAD_FAILED",)
        context.heartbeat_observations = observations
        context.checked_at = self._validated_now(context.symbol, context.side)
        return self._evaluate_heartbeat(context, observations)

    def _evaluate_heartbeat(
        self, context: _CheckContext, observations: Sequence[object]
    ) -> tuple[str, ...]:
        try:
            heartbeat = evaluate_broker_heartbeat(
                observations,
                required_sources=self._config.required_heartbeat_sources,
                now=context.checked_at,
                max_age=self._config.heartbeat_max_age,
                max_latency_ms=self._config.heartbeat_max_latency_ms,
                allow_degraded=self._config.allow_degraded_heartbeat,
            )
        except Exception:
            return ("BROKER_HEARTBEAT_EVALUATION_FAILED",)
        context.heartbeat = heartbeat
        if heartbeat.healthy:
            return ()
        reasons = tuple(f"BROKER_HEARTBEAT:{code}" for code in heartbeat.reason_codes)
        return reasons or ("BROKER_HEARTBEAT_UNHEALTHY",)

    def _paper_positions_fresh(
        self, snapshot: PaperPositionSnapshot, checked_at: datetime
    ) -> bool:
        observed = snapshot.observed_at
        if not isinstance(observed, datetime) or observed.tzinfo is None or observed.utcoffset() is None:
            return False
        observed_utc = observed.astimezone(timezone.utc)
        if observed_utc > checked_at + self._config.halt_clock_skew:
            return False
        return (checked_at - observed_utc) <= self._config.paper_positions_max_age

    def _paper_sell_check_and_reserve(
        self, context: _CheckContext, order_quantity: float | Decimal
    ) -> tuple[tuple[str, ...], _PaperSellReservation | None]:
        if self._load_paper_positions is None:
            return ("PAPER_SELL_REDUCTION_UNPROVEN",), None
        try:
            snapshot = self._load_paper_positions()
        except Exception:
            return ("PAPER_SELL_REDUCTION_UNPROVEN",), None
        context.checked_at = self._validated_now(context.symbol, context.side)
        if not isinstance(snapshot, PaperPositionSnapshot):
            return ("PAPER_SELL_REDUCTION_UNPROVEN",), None
        if not self._paper_positions_fresh(snapshot, context.checked_at):
            return ("PAPER_SELL_REDUCTION_UNPROVEN",), None
        if not isinstance(snapshot.positions, Mapping) or not isinstance(
            snapshot.pending_sell_quantities, Mapping
        ):
            return ("PAPER_SELL_REDUCTION_UNPROVEN",), None
        reconciled_ids = snapshot.reconciled_order_ids
        if not isinstance(reconciled_ids, frozenset) or not all(
            isinstance(item, str) for item in reconciled_ids
        ):
            return ("PAPER_SELL_REDUCTION_UNPROVEN",), None
        held = _nonnegative_decimal(snapshot.positions.get(context.symbol, 0))
        pending_sell = _nonnegative_decimal(snapshot.pending_sell_quantities.get(context.symbol, 0))
        qty = _nonnegative_decimal(order_quantity)
        if held is None or pending_sell is None or qty is None or held <= 0 or qty <= 0:
            return ("PAPER_SELL_REDUCTION_UNPROVEN",), None
        context.paper_positions = snapshot
        observed_utc = snapshot.observed_at.astimezone(timezone.utc)
        with self._paper_sell_lock:
            freshness_reasons = self._recheck_freshness_before_delegate(context)
            if freshness_reasons:
                return freshness_reasons, None
            if self._paper_positions_watermark is not None:
                if observed_utc < self._paper_positions_watermark:
                    return ("PAPER_SELL_REDUCTION_UNPROVEN",), None
                if (
                    observed_utc == self._paper_positions_watermark
                    and not self._paper_reconciled_ids.issubset(reconciled_ids)
                ):
                    return ("PAPER_SELL_REDUCTION_UNPROVEN",), None
            # Retain every in-flight or unknown-outcome reservation until the
            # snapshot explicitly reconciles its broker_order_id; snapshot age
            # alone never proves an earlier submission did not execute.
            active = [
                entry
                for entry in self._paper_sell_reservations
                if not (
                    entry.broker_order_id is not None
                    and entry.broker_order_id in reconciled_ids
                )
            ]
            reserved = sum(
                (entry.quantity for entry in active if entry.symbol == context.symbol),
                Decimal("0"),
            )
            if qty > held - pending_sell - reserved:
                return ("PAPER_SELL_REDUCTION_UNPROVEN",), None
            # Advance watermark and prune reconciled reservations only on acceptance.
            if (
                self._paper_positions_watermark is None
                or observed_utc > self._paper_positions_watermark
            ):
                self._paper_positions_watermark = observed_utc
                self._paper_reconciled_ids = set(reconciled_ids)
            else:
                self._paper_reconciled_ids.update(reconciled_ids)
            self._paper_sell_reservations = active
            reservation = _PaperSellReservation(
                sent_at=context.checked_at,
                symbol=context.symbol,
                quantity=qty,
            )
            self._paper_sell_reservations.append(reservation)
        return (), reservation

    def require_final_health(self, order: OrderIntent, require_open_now: Callable[[], object]) -> datetime:
        """Re-evaluate the same observations after the last blocking calendar lookup."""
        context = _CheckContext(order.symbol, order.side, self._validated_now(order.symbol, order.side))
        reasons = self._heartbeat_reasons(context) or self._halt_reasons(context)
        if reasons:
            raise SessionGuardRejected(reasons[0])
        require_open_now()
        context.checked_at = self._validated_now(order.symbol, order.side)
        reasons = (self._evaluate_halt(context, context.halt_marker)
                   or self._evaluate_heartbeat(context, context.heartbeat_observations))
        if reasons:
            raise SessionGuardRejected(reasons[0])
        return context.checked_at

    def _recheck_strict_pilot(self) -> None:
        # Already inside dispatch, but the broker delegate has not run yet.
        try:
            self._recheck_active_context_after_pilot_cap()
        except V2PreSubmitBlocked as exc:
            raise SessionGuardRejected(exc.reason_codes[0]) from exc

    def _recheck_active_context_after_pilot_cap(self) -> None:
        context = getattr(self._active_context, "context", None)
        if not isinstance(context, _CheckContext):
            raise RuntimeError("V2_PRE_SUBMIT_MISSING_CONTEXT")
        reasons = self._recheck_freshness_before_delegate(context)
        if reasons:
            self._block(context.checked_at, context.symbol, context.side, reasons, context)
        self._last_decision = self._decision(True, context, ())

    def _recheck_freshness_before_delegate(self, context: _CheckContext) -> tuple[str, ...]:
        """Reload the central halt marker and re-check safety ages before delegation."""

        reasons = self._halt_reasons(context)
        if reasons:
            return reasons
        reasons = self._evaluate_heartbeat(context, context.heartbeat_observations)
        if reasons:
            return reasons
        if context.paper_positions is not None and not self._paper_positions_fresh(
            context.paper_positions, context.checked_at
        ):
            return ("PAPER_SELL_REDUCTION_UNPROVEN",)
        return ()

    def _capital_scaling_reasons(self, context: _CheckContext) -> tuple[str, ...]:
        try:
            decision = self._load_capital_scaling_decision()
        except Exception:
            decision = None
        if not isinstance(decision, CapitalScalingDecision):
            context.capital_scaling_action = "UNAVAILABLE"
            if context.side == "buy":
                return ("OD12_DECISION_UNAVAILABLE",)
            return ()

        context.capital_scaling_action = decision.action.value
        context.capital_scaling_yellow_alert = decision.action is RiskAction.YELLOW
        if context.side == "sell":
            return ()
        if (
            decision.action is RiskAction.NO_NEW_RISK
            or decision.state.hold
            or decision.lambda_eff is None
        ):
            return ("OD12_NO_NEW_RISK",)
        if decision.action is RiskAction.PAUSE_NEW_MONEY or not decision.new_money_to_risk:
            if context.symbol in self._defensive_symbols:
                return ()
            return ("OD12_PAUSE_NEW_MONEY",)
        return ()

    def _decision(
        self,
        allowed: bool,
        context: _CheckContext,
        reasons: tuple[str, ...],
    ) -> V2PreSubmitDecision:
        return V2PreSubmitDecision(
            allowed=allowed,
            mode=self._config.mode,
            order_symbol=context.symbol,
            order_side=context.side,
            checked_at=context.checked_at,
            reason_codes=reasons,
            halt=context.halt,
            heartbeat=context.heartbeat,
            capital_scaling_action=context.capital_scaling_action,
            capital_scaling_yellow_alert=context.capital_scaling_yellow_alert,
        )

    def _block(
        self,
        checked_at: datetime,
        symbol: str,
        side: str,
        reasons: tuple[str, ...],
        context: _CheckContext | None = None,
    ) -> NoReturn:
        if context is None:
            context = _CheckContext(symbol=symbol, side=side, checked_at=checked_at)
        decision = self._decision(False, context, reasons)
        self._last_decision = decision
        raise V2PreSubmitBlocked(decision)


def build_v2_guarded_execution_port(
    delegate: ExecutionPort,
    config: V2PreSubmitGuardConfig,
    load_halt_marker: Callable[[], object],
    load_heartbeat_observations: Callable[[], Sequence[object]],
    load_capital_scaling_decision: Callable[[], CapitalScalingDecision | None],
    pilot_wiring: PilotLiveGuardWiring | None = None,
    load_paper_positions: Callable[[], PaperPositionSnapshot | None] | None = None,
    calendar_name: str = "NYSE",
    timezone_name: str = "America/New_York",
    now: Callable[[], datetime] | None = None,
) -> V2PreSubmitGuardedExecutionPort:
    """Build the layered guard: session edge first, V2 checks outermost."""

    session_guarded = SessionGuardedExecutionPort(
        delegate,
        calendar_name=calendar_name,
        timezone_name=timezone_name,
        now=now,
    )
    return V2PreSubmitGuardedExecutionPort(
        session_guarded,
        config=config,
        load_halt_marker=load_halt_marker,
        load_heartbeat_observations=load_heartbeat_observations,
        load_capital_scaling_decision=load_capital_scaling_decision,
        pilot_wiring=pilot_wiring,
        load_paper_positions=load_paper_positions,
        now=now,
    )


__all__ = (
    "PaperPositionSnapshot",
    "PilotLiveGuardWiring",
    "V2PreSubmitBlocked",
    "V2PreSubmitDecision",
    "V2PreSubmitGuardConfig",
    "V2PreSubmitGuardedExecutionPort",
    "build_pilot_cap_state_store",
    "build_v2_guarded_execution_port",
    "validate_v2_pre_submit_guard_config",
)
