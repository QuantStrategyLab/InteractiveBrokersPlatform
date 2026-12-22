"""XNYS close dates and ephemeral adjusted price history for one V2 decision."""

from collections.abc import Mapping
from datetime import date, timedelta
from functools import lru_cache
from itertools import pairwise
import math
import os
from types import MappingProxyType

import pandas_market_calendars as mcal
import requests

SYMBOLS = ("GLD", "IEF", "QLD", "QQQ", "SCHD", "SHY", "SPY", "XLK")


@lru_cache(maxsize=8)
def sessions(day: date) -> tuple[date, ...]:
    schedule = mcal.get_calendar("NYSE").schedule(day - timedelta(days=550), day)
    days = tuple(stamp.date() for stamp in schedule.index)
    if len(days) < 201 or days[-1] != day:
        raise ValueError("INVALID_SIGNAL_DATE")
    return days


def signal_date_for(day: date) -> date:
    return sessions(day)[-2]


def _prices(symbol: str, start: date, signal: date, key: str) -> dict[date, float]:
    response = requests.get(
        f"https://api.tiingo.com/tiingo/daily/{symbol}/prices",
        params={"startDate": start.isoformat(), "endDate": signal.isoformat(), "format": "json"},
        headers={"Authorization": "Token " + key}, timeout=15, allow_redirects=False,
    )
    if response.status_code != 200:
        raise ValueError("history_unavailable")
    prices = {}
    for row in response.json():
        day = date.fromisoformat(row["date"][:10])
        if day > signal:
            continue
        close = row["adjClose"]
        if type(close) not in (int, float) or not math.isfinite(close) or close <= 0 or day in prices:
            raise ValueError("invalid_history")
        prices[day] = close
    return prices


@lru_cache(maxsize=8)
def signal_inputs(day: date) -> tuple[Mapping[str, tuple[float, ...]], tuple[float, ...]]:
    days = sessions(day)
    ends = [a for a, b in pairwise(days) if a.month != b.month][-13:]
    key = os.environ["TIINGO_API_KEY"]
    if not key or key.strip() != key or len(ends) != 13 or ends[-1] != days[-2]:
        raise ValueError("history_unavailable")
    monthly = {}
    spy = ()
    for symbol in SYMBOLS:
        prices = _prices(symbol, ends[0], days[-2], key)
        monthly[symbol] = tuple(prices[b] / prices[a] - 1 for a, b in pairwise(ends))
        if symbol == "SPY":
            spy = tuple(prices[d] for d in days[-201:-1])
    return MappingProxyType(monthly), spy


def registration_closes(day: date, window: int) -> list[float]:
    days = sessions(day)[-window - 1:-1]
    prices = _prices("SPY", days[0], days[-1], os.environ["TIINGO_API_KEY"])
    return [prices[d] for d in days]
