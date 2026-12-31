"""Read-only broker snapshots used by the pilot and reconciliation."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import math
import time
from typing import Any

from ._execution_settled_cash import _coerce_float, _settled_cash_from_rows

SETTLED_CASH_MAX_AGE_SECONDS = 30.0
SETTLED_CASH_REFRESH_TIMEOUT_SECONDS = 10.0


class IBKRReconciliationReadError(RuntimeError):
    """Raised when a required read-only broker surface cannot be reconciled."""


def load_read_only_open_trades(ib: Any) -> tuple[Any, ...]:
    """Read one completed all-client snapshot, retaining unresolved cache rows.

    This is the blocking ib_insync API, not the native fire-and-forget method.
    An empty local cache or a missing response cannot establish an empty book.
    Cached active trades remain conservative evidence until terminal updates or
    reconciliation resolve them; this reader never cancels or binds orders.
    """
    request_all_open_orders = getattr(ib, "reqAllOpenOrders", None)
    open_trades = getattr(ib, "openTrades", None)
    if not callable(request_all_open_orders) or not callable(open_trades):
        raise IBKRReconciliationReadError(
            "IBKR reconciliation requires read-only all-open-orders support."
        )
    original_timeout = getattr(ib, "RequestTimeout", 0)
    original_raise_errors = getattr(ib, "RaiseRequestErrors", False)
    try:
        timeout = float(original_timeout)
    except (TypeError, ValueError):
        timeout = 0.0
    # An operational read deadline, not a financial risk threshold. Preserve a
    # shorter existing deadline and restore both SDK settings on every exit.
    timeout = min(timeout, 10.0) if math.isfinite(timeout) and timeout > 0 else 10.0
    try:
        ib.RequestTimeout = timeout
        ib.RaiseRequestErrors = True
        snapshot = request_all_open_orders()
        cached = open_trades()
        if not isinstance(snapshot, (list, tuple)) or not isinstance(cached, (list, tuple)):
            raise IBKRReconciliationReadError("IBKR open-order snapshot is incomplete.")
        # ib_insync returns the same Trade objects through both surfaces. Do
        # not count those objects twice, or discard a locally pending submit
        # merely because it was absent from this point-in-time response.
        return tuple({id(trade): trade for trade in (*snapshot, *cached)}.values())
    except Exception:
        raise IBKRReconciliationReadError(
            "IBKR reconciliation could not load all active orders."
        ) from None
    finally:
        ib.RequestTimeout = original_timeout
        ib.RaiseRequestErrors = original_raise_errors


def _load_recent_executions(ib: Any, *, execution_filter: Any = None, require_response: bool = False) -> tuple[Any, ...]:
    request_executions = getattr(ib, "reqExecutions", None)
    if not callable(request_executions):
        raise IBKRReconciliationReadError(
            "IBKR reconciliation requires read-only recent-executions support."
        )
    original_raise_errors = getattr(ib, "RaiseRequestErrors", False)
    try:
        if require_response:
            ib.RaiseRequestErrors = True
        result = request_executions(execution_filter) if execution_filter is not None else request_executions()
        if require_response and not isinstance(result, (list, tuple)):
            raise IBKRReconciliationReadError("IBKR recent-executions response is incomplete.")
        return tuple(result or ())
    except Exception as exc:
        raise IBKRReconciliationReadError(
            "IBKR reconciliation could not load recent executions."
        ) from exc
    finally:
        if require_response:
            ib.RaiseRequestErrors = original_raise_errors


def _facade_attr(name: str, default: Any) -> Any:
    import sys
    mod = sys.modules.get("interactive_brokers_platform.application.execution_service")
    return getattr(mod, name, default) if mod is not None else default


def _normalize_account_ids(account_ids=None) -> tuple[str, ...]:
    if account_ids is None:
        return ()
    if isinstance(account_ids, str):
        candidates = [account_ids]
    else:
        candidates = list(account_ids)
    normalized = []
    for candidate in candidates:
        text = str(candidate or "").strip()
        if text:
            normalized.append(text)
    return tuple(dict.fromkeys(normalized))


def _settled_cash_for_currency(ib, *, currency, account_ids=None, sources=None) -> float | None:
    """Require settlement updates received during a completed, bounded refresh.

    accountValues() is only a cache. Its contents, and a refresh completion
    without a matching settlement update, cannot establish spending authority.
    """
    selected = _normalize_account_ids(account_ids)
    event = getattr(ib, "accountValueEvent", None)
    refresh = getattr(ib, "reqAccountUpdates", None)
    if (
        not callable(refresh) or not callable(getattr(event, "connect", None))
        or not callable(getattr(event, "disconnect", None))
    ):
        return None
    original_timeout = getattr(ib, "RequestTimeout", 0)
    original_raise_errors = getattr(ib, "RaiseRequestErrors", False)
    rows = []

    def observe(row):
        rows.append((row, time.monotonic()))

    try:
        # Preview callers may omit routing. Cache rows can identify the one
        # account to refresh, but their amounts never provide the buy budget.
        if not selected:
            selected = tuple(dict.fromkeys(
                str(getattr(row, "account", "") or "").strip()
                for row in ib.accountValues() or ()
                if str(getattr(row, "account", "") or "").strip()
            ))
        if len(selected) != 1:
            return None
        timeout = _coerce_float(original_timeout)
        ib.RequestTimeout = (
            min(timeout, SETTLED_CASH_REFRESH_TIMEOUT_SECONDS)
            if timeout is not None and math.isfinite(timeout) and timeout > 0
            else SETTLED_CASH_REFRESH_TIMEOUT_SECONDS
        )
        ib.RaiseRequestErrors = True
        # Connecting already subscribed. A repeated subscription can stay silent.
        ib.client.reqAccountUpdates(False, selected[0])
        event.connect(observe)
        started = time.monotonic()
        # Pinned ib_insync blocks until accountDownloadEnd or raises on timeout.
        refresh(selected[0])
        completed = time.monotonic()
        if not 0 <= completed - started <= SETTLED_CASH_MAX_AGE_SECONDS:
            return None
        now = _facade_attr('datetime', datetime).now(timezone.utc)
        return _settled_cash_from_rows(
            rows,
            currency=currency,
            selected=selected,
            completed=completed,
            now=now,
            max_age=SETTLED_CASH_MAX_AGE_SECONDS,
            sources=sources,
        )
    except Exception:
        # Missing API, incomplete refresh and broker read errors stay unknown.
        return None
    finally:
        event.disconnect(observe)
        ib.RequestTimeout = original_timeout
        ib.RaiseRequestErrors = original_raise_errors


def _finite_decimal_text(value: Any) -> str | None:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not amount.is_finite():
        return None
    return format(amount, "f")


def _position_decimal_text(value: Any) -> str | None:
    """Finite decimal text bounded to 8 fractional / 15 total digits, else None."""
    if isinstance(value, bool):
        return None
    text = _finite_decimal_text(value)
    if text is None:
        return None
    amount = Decimal(text).quantize(Decimal("0.00000001")).normalize()
    if amount == 0:
        amount = Decimal(0)
    text = format(amount, "f")
    whole, _, fraction = text.lstrip("-").partition(".")
    if len(whole) + len(fraction) > 15:
        return None
    return text
