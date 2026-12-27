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
from quant_platform_kit.risk import SmaHysteresisRegimeConfig, evaluate_sma_hysteresis_regime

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


def _month_ends(days: tuple[date, ...]) -> list[date]:
    return [a for a, b in pairwise(days) if a.month != b.month]


def month_end_for(day: date) -> date:
    return _month_ends(sessions(day))[-1]


def _prior(days, ends, prices, config: SmaHysteresisRegimeConfig) -> bool:
    # Inside the band both possible inputs survive. The most recent earlier
    # month end where both produce the same output fixes every later hold.
    for end in reversed(ends[:-1]):
        stop = days.index(end) + 1
        if stop < config.sma_window:
            break
        closes = [prices[d] for d in days[stop - config.sma_window:stop]]
        decisions = [
            evaluate_sma_hysteresis_regime(closes=closes, prior_risk_on=prior, config=config)
            for prior in (False, True)
        ]
        if not all(d.is_valid for d in decisions):
            raise ValueError("invalid_history")
        if decisions[0].risk_on == decisions[1].risk_on:
            return decisions[0].risk_on
    raise ValueError("undetermined_prior_regime")


def _inputs(day: date, config: SmaHysteresisRegimeConfig | None):
    days = sessions(day)
    ends = _month_ends(days)
    key = os.environ["TIINGO_API_KEY"]
    if not key or key.strip() != key or len(ends) < 13:
        raise ValueError("history_unavailable")
    monthly = {}
    prior = None
    for symbol in SYMBOLS:
        start = days[0] if config and symbol == "SPY" else ends[-13]
        prices = _prices(symbol, start, ends[-1], key)
        monthly[symbol] = tuple(prices[b] / prices[a] - 1 for a, b in pairwise(ends[-13:]))
        if symbol == "SPY":
            stop = days.index(ends[-1]) + 1
            spy = tuple(prices[d] for d in days[stop - 200:stop])
            if config:
                prior = _prior(days, ends, prices, config)
    return MappingProxyType(monthly), spy, prior


@lru_cache(maxsize=8)
def signal_inputs(day: date) -> tuple[Mapping[str, tuple[float, ...]], tuple[float, ...]]:
    monthly, spy, _ = _inputs(day, None)
    return monthly, spy


def registration_inputs(day: date, config: SmaHysteresisRegimeConfig):
    return _inputs(day, config)
