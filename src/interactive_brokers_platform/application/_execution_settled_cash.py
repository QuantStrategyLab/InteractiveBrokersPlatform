"""Settled cash parsing and account update validation."""
from __future__ import annotations

import math
import re
import string
from datetime import date, datetime
from decimal import Decimal


def _matches_account(account_id: str | None, selected_account_ids: tuple[str, ...]) -> bool:
    if not selected_account_ids:
        return True
    return str(account_id or "").strip() in selected_account_ids


def _coerce_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


_SETTLED_TAGS = {"SettledCash", "SettledCashByDate"}
_CASH_CAP_TAGS = {"TotalCashValue", "CashBalance"}
_DATED_CASH = re.compile(
    r"([0-9]{8}):([+-]?[0-9]+(?:\.[0-9]+)?)"
    rf"(?:\Z|[{re.escape(string.punctuation)}\s]+(?=[0-9]{{8}}:))"
)


def _settled_amount(tag, value) -> Decimal | None:
    """Use the lowest reported balance across all settlement dates."""
    try:
        if tag == "SettledCash" and _coerce_float(value) is not None:
            amount = Decimal(str(value))
        elif tag == "SettledCashByDate" and isinstance(value, str):
            value = value.strip()
            amounts = []
            pos = 0
            while pos < len(value):
                match = _DATED_CASH.match(value, pos)
                if not match:
                    return None
                date.fromisoformat(match[1])
                amounts.append(Decimal(match[2]))
                pos = match.end()
            amount = min(amounts)
        else:
            return None
        return amount if amount.is_finite() and math.isfinite(float(amount)) else None
    except (ArithmeticError, ValueError):
        return None


def _invalid_cash_update(row, value, *, now, max_age) -> bool:
    invalid = value is None or not math.isfinite(value) or value <= 0 or bool(getattr(row, "modelCode", ""))
    invalid = invalid or bool(getattr(row, "stale", False))
    for field in ("as_of", "observed_at"):
        stamp = getattr(row, field, None)
        if stamp is not None and (
            not isinstance(stamp, datetime) or stamp.tzinfo is None
            or not 0 <= (now - stamp).total_seconds() <= max_age
        ):
            invalid = True
    return invalid


def _downloaded_settled_amount(row, tag, *, received, completed, now, max_age) -> Decimal | None:
    if getattr(row, "modelCode", ""):
        return None
    if not 0 <= completed - received <= max_age:
        return None
    if getattr(row, "stale", False):
        return None
    for field in ("as_of", "observed_at"):
        stamp = getattr(row, field, None)
        if stamp is not None and (
            not isinstance(stamp, datetime) or stamp.tzinfo is None
            or not 0 <= (now - stamp).total_seconds() <= max_age
        ):
            return None
    return _settled_amount(tag, getattr(row, "value", None))


def _settled_cash_from_rows(rows, *, currency, selected, completed, now, max_age, sources) -> float | None:
    amounts = {}
    cash_caps = []
    for row, received in rows:
        if str(getattr(row, "currency", "")).strip().upper() != currency.upper():
            continue
        account = str(getattr(row, "account", "") or "").strip() or None
        if not _matches_account(account, selected):
            continue
        tag = str(getattr(row, "tag", "")).strip().removeprefix("$LEDGER-")
        if tag in _CASH_CAP_TAGS:
            cash_caps.append(getattr(row, "value", None))
        if tag not in _SETTLED_TAGS:
            continue
        value = _downloaded_settled_amount(
            row, tag, received=received, completed=completed, now=now, max_age=max_age,
        )
        if value is None or amounts.setdefault(tag, value) != value:
            return None
    return _capped_settled_cash(amounts, cash_caps, sources)


def _capped_settled_cash(amounts, cash_caps, sources) -> float | None:
    if not amounts:
        return None
    settled = float(min(amounts.values()))
    if "SettledCashByDate" in amounts:
        for raw in cash_caps:
            cash = _coerce_float(raw)
            if cash is None or not math.isfinite(cash):
                return None
            settled = min(settled, cash)
    if sources is not None:
        sources.update(amounts)
    return settled
