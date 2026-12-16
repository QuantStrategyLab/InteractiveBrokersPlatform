"""Read-only quote sampling primitives for the isolated paper service.

The module is order-free and execution-free: it validates the requested
symbol list, reads bid/ask/last-update time from IBKR tickers, measures
subscribe-to-first-quote latency per symbol, and classifies every row.  It
never opens a Gateway session and never imports an order or execution
module; the HTTP route supplies the already-connected read-only client.

Polling uses the connected client's own event-loop waiter (``IB.sleep`` or
``IB.waitOnUpdate``), never ``time.sleep``: a blocking sleep would stop
ib_insync from delivering the queued quote updates the sampler is waiting
for.
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

# Strategy sleeves, leveraged controls, plus the repository's safe-haven
# short-term T-bill ETF (``runtime_wiring.SAFE_HAVEN`` defaults to BIL).
DEFAULT_QUOTE_SAMPLE_SYMBOLS: tuple[str, ...] = (
    "QLD",
    "QQQ",
    "GLD",
    "SHY",
    "IEF",
    "XLK",
    "QUAL",
    "SCHD",
    "AVUV",
    "TQQQ",
    "SOXL",
    "BIL",
)
MAX_QUOTE_SAMPLE_SYMBOLS = 30
MAX_QUOTE_SYMBOL_LENGTH = 10
MAX_QUOTE_AGE_SECONDS = 120.0
DEFAULT_QUOTE_WAIT_SECONDS = 3.0
DEFAULT_QUOTE_POLL_INTERVAL_SECONDS = 0.05
DEFAULT_QUALIFICATION_TIMEOUT_SECONDS = 1.0

# Paper/live defaults used by ``runtime_config_support.resolve_ib_gateway_port``
# (paper ``4002``) plus the TWS paper/live defaults.  The route refuses a
# paper-mode configuration whose effective port is not a known paper port, so
# an unset or live port can never be used for this sampler.
PAPER_GATEWAY_PORTS: frozenset[int] = frozenset({4002, 7497})
LIVE_GATEWAY_PORTS: frozenset[int] = frozenset({4001, 7496})

MARKET_DATA_TYPE_LIVE = 1
MARKET_DATA_TYPE_FROZEN = 2
MARKET_DATA_TYPE_DELAYED = 3
MARKET_DATA_TYPE_DELAYED_FROZEN = 4
# Same order as the QPK quote helper used by /dry-run: prefer delayed data
# first so an account without live subscriptions does not emit entitlement
# errors before falling back.
FALLBACK_MARKET_DATA_TYPES: tuple[int, ...] = (
    MARKET_DATA_TYPE_DELAYED,
    MARKET_DATA_TYPE_DELAYED_FROZEN,
    MARKET_DATA_TYPE_LIVE,
    MARKET_DATA_TYPE_FROZEN,
)
_MARKET_DATA_TYPE_VALUES = frozenset(FALLBACK_MARKET_DATA_TYPES)
_WARNING_ERROR_CODES = frozenset({110, 165, 202, 399, 404, 434, 492, 10167})
# Code 300 is the SDK/cancel artifact that follows an entitlement error when a
# subscription is cancelled; it must not replace the original error row.
_CANCEL_ERROR_CODES = frozenset({300})
_MISSING_ATTR = object()

_SYMBOL_PATTERN = re.compile(r"^[A-Z][A-Z.]{0,9}$")


class QuoteSampleValidationError(ValueError):
    """Raised when a requested symbol list is not safe to sample."""


@dataclass(frozen=True)
class QuoteSample:
    """One symbol's read-only quote observation.

    ``last_update_time`` is the SDK ticker's ``time`` field: the local time
    when ib_insync last processed a data packet for that ticker.  It is not an
    exchange quote timestamp.  ``market_data_type`` is the IBKR market-data
    type (1 live, 2 frozen, 3 delayed, 4 delayed-frozen) in effect for the
    subscription that produced the row.  ``error`` carries a stable code (not
    broker text) when qualification, subscription, or market data failed.
    """

    symbol: str
    bid: float | None = None
    ask: float | None = None
    last_update_time: datetime | None = None
    latency_ms: float | None = None
    market_data_type: int | None = None
    error: str | None = None
    error_code: int | None = None


@dataclass
class _PendingQuote:
    contract: Any
    ticker: Any
    first_subscribed_at: float
    market_data_type: int
    ready_at: float | None = None


def validate_symbols(
    symbols: Iterable[str],
    *,
    max_symbols: int = MAX_QUOTE_SAMPLE_SYMBOLS,
) -> tuple[str, ...]:
    """Return validated, de-duplicated symbols in request order.

    Valid symbols are uppercase ``A-Z`` optionally containing ``.`` (for
    example ``BRK.B``), at most 10 characters, and at most ``max_symbols``
    entries.  Surrounding or embedded whitespace and control characters are
    rejected rather than stripped.  Anything else is rejected before a
    broker connection is opened.
    """

    if isinstance(symbols, (str, bytes)) or isinstance(symbols, Mapping):
        raise QuoteSampleValidationError("symbols_must_be_a_list")
    try:
        candidates = tuple(symbols)
    except TypeError as exc:
        raise QuoteSampleValidationError("symbols_must_be_a_list") from exc
    if not candidates:
        raise QuoteSampleValidationError("symbols_must_not_be_empty")
    if len(candidates) > max_symbols:
        raise QuoteSampleValidationError("too_many_symbols")

    validated: list[str] = []
    seen: set[str] = set()
    for raw_symbol in candidates:
        if not isinstance(raw_symbol, str):
            raise QuoteSampleValidationError("symbol_must_be_a_string")
        if not raw_symbol:
            raise QuoteSampleValidationError("symbol_must_not_be_empty")
        if any(
            character.isspace() or ord(character) < 0x20 or ord(character) == 0x7F
            for character in raw_symbol
        ):
            raise QuoteSampleValidationError(
                "symbol_must_not_contain_whitespace_or_control_characters"
            )
        if len(raw_symbol) > MAX_QUOTE_SYMBOL_LENGTH:
            raise QuoteSampleValidationError("symbol_too_long")
        if (
            not _SYMBOL_PATTERN.fullmatch(raw_symbol)
            or raw_symbol.endswith(".")
            or ".." in raw_symbol
        ):
            raise QuoteSampleValidationError(
                "symbol_must_be_uppercase_a_z_or_dot"
            )
        if raw_symbol in seen:
            continue
        seen.add(raw_symbol)
        validated.append(raw_symbol)
    return tuple(validated)


def quote_sample_refusal(
    *,
    dry_run_only: bool,
    runtime_target_enabled: bool,
    raw_runtime_target_enabled: bool,
    ib_gateway_mode: object,
    ib_gateway_port: object,
    runtime_target_execution_mode: object,
    runtime_target_present: bool,
) -> tuple[int, str] | None:
    """Return ``(http_status, reason)`` when sampling must be refused.

    The paper-only checks mirror ``_paper_command_consumer_runtime_is_isolated``:
    a present runtime target whose execution mode is ``paper`` and a configured
    Gateway mode of ``paper``.  The raw ``RUNTIME_TARGET_ENABLED`` value is
    checked separately because ``PlatformRuntimeSettings.runtime_target_enabled``
    is a conjunction that can be false while the raw switch is true (for
    example a PAUSED live-continuity target).

    The effective Gateway port must also be a configured paper port.  A
    paper-mode configuration pointing at a live port is refused before any
    Gateway connection is attempted.
    """

    if raw_runtime_target_enabled or runtime_target_enabled:
        return 409, "runtime_target_enabled"
    if not dry_run_only:
        return 403, "dry_run_only_required"
    if _normalized_mode(ib_gateway_mode) != "paper":
        return 409, "paper_gateway_required"
    if not _is_paper_gateway_port(ib_gateway_port):
        return 409, "paper_gateway_port_required"
    if (
        not runtime_target_present
        or _normalized_mode(runtime_target_execution_mode) != "paper"
    ):
        return 409, "paper_runtime_target_required"
    return None


def _normalized_mode(value: object) -> str:
    return str(value or "").strip().lower()


def _is_paper_gateway_port(value: object) -> bool:
    if isinstance(value, bool):
        return False
    try:
        port = int(value)
    except (TypeError, ValueError):
        return False
    return port in PAPER_GATEWAY_PORTS and port not in LIVE_GATEWAY_PORTS


def sample_quotes(
    symbols: Iterable[str] = DEFAULT_QUOTE_SAMPLE_SYMBOLS,
    *,
    quote_source: Callable[[tuple[str, ...]], Mapping[str, Any] | None],
    now: datetime | None = None,
    clock: Callable[[], float] = time.perf_counter,
    max_quote_age_seconds: float = MAX_QUOTE_AGE_SECONDS,
) -> dict[str, Any]:
    """Sample one quote per symbol and classify every row.

    ``quote_source`` receives the validated symbol tuple once and returns a
    mapping keyed by symbol.  Each value may expose ``bid``/``bid_price``,
    ``ask``/``ask_price``, ``last_update_time``/``time``, ``market_data_type``,
    ``latency_ms``, ``error`` and ``error_code``.  A missing, stale, crossed,
    errored, or malformed quote is reported in its row and never aborts the
    response for the other symbols.
    """

    validated = validate_symbols(symbols)
    if not callable(quote_source):
        raise TypeError("quote_source must be callable")

    started = clock()
    snapshots = quote_source(validated)
    request_to_quote_ms = max((clock() - started) * 1000.0, 0.0)
    if snapshots is None:
        snapshots = {}
    if not isinstance(snapshots, Mapping):
        raise TypeError("quote_source must return a mapping")

    reference_now = now or datetime.now(timezone.utc)
    if reference_now.tzinfo is None:
        reference_now = reference_now.replace(tzinfo=timezone.utc)

    rows: list[dict[str, Any]] = []
    for symbol in validated:
        try:
            row = _build_quote_row(
                symbol,
                snapshots.get(symbol),
                reference_now=reference_now,
                default_latency_ms=request_to_quote_ms,
                max_quote_age_seconds=float(max_quote_age_seconds),
            )
        except Exception:
            row = _empty_row(
                symbol,
                status="error",
                latency_ms=request_to_quote_ms,
                issue="quote_unreadable",
            )
        rows.append(row)

    return {
        "status": "ok",
        "quotes": rows,
        "count": len(rows),
        "sampled_at": reference_now.isoformat(),
        "max_quote_age_seconds": float(max_quote_age_seconds),
    }


def fetch_quote_samples(
    ib: Any,
    symbols: Iterable[str],
    *,
    clock: Callable[[], float] = time.perf_counter,
    wait_seconds: float = DEFAULT_QUOTE_WAIT_SECONDS,
    poll_interval_seconds: float = DEFAULT_QUOTE_POLL_INTERVAL_SECONDS,
    qualification_timeout_seconds: float = DEFAULT_QUALIFICATION_TIMEOUT_SECONDS,
    realtime_only: bool = False,
    exchange: str = "SMART",
    currency: str = "USD",
    stock_factory: Callable[..., Any] | None = None,
) -> dict[str, QuoteSample]:
    """Fetch one quote per symbol with the read-only IBKR client calls.

    Only ``qualifyContracts``, ``reqMarketDataType``, ``reqMktData`` and
    ``cancelMktData`` are used.  All contracts are qualified and subscribed
    before the first poll, so a slow qualification for a later symbol cannot
    inflate an earlier symbol's latency.  Latency starts at that symbol's
    first ``reqMktData`` call across market-data-type fallbacks and stops at
    the first usable two-sided quote, or at the attempt deadline when no
    usable quote arrives.

    Qualification is bounded by ``qualification_timeout_seconds`` per symbol
    inside one overall ``wait_seconds + qualification_timeout_seconds``
    budget, using the client's ``RequestTimeout`` setting.  A hung
    qualification therefore yields an ``error`` row for that symbol only.

    With realtime_only, wait for a live type callback for each request. Otherwise
    market data is requested with the same delayed/frozen fallback sequence
    as the QPK quote helper used by ``/dry-run``.  Async ``errorEvent``
    messages are mapped back to the symbol by contract or request ID and
    surface as error rows for symbols that never produce a quote.
    """

    validated = validate_symbols(symbols)
    if stock_factory is None:
        from ib_insync import Stock

        stock_factory = Stock

    wait_budget = max(float(wait_seconds), 0.0)
    qualification_timeout = max(float(qualification_timeout_seconds), 0.0)
    started = clock()
    overall_deadline = started + wait_budget + qualification_timeout

    results: dict[str, QuoteSample] = {}
    contracts: dict[str, Any] = {}
    last_tickers: dict[str, Any] = {}
    last_market_data_types: dict[str, int] = {}
    first_subscribed: dict[str, float] = {}
    market_data_errors: dict[str, int] = {}
    requested = set(validated)
    contract_symbols: dict[int, str] = {}

    setter = getattr(ib, "reqMarketDataType", None)
    data_types = (
        FALLBACK_MARKET_DATA_TYPES
        if callable(setter) and not realtime_only
        else (MARKET_DATA_TYPE_LIVE,)
    )
    error_event = getattr(ib, "errorEvent", None)
    error_handler_registered = False
    original_request_timeout = getattr(ib, "RequestTimeout", _MISSING_ATTR)

    def on_market_data_error(
        request_id: Any, error_code: Any, _error_string: Any, contract: Any
    ) -> None:
        _capture_market_data_error(
            ib,
            request_id=request_id,
            error_code=error_code,
            contract=contract,
            requested=requested,
            contract_symbols=contract_symbols,
            results=results,
            errors=market_data_errors,
        )

    try:
        if error_event is not None:
            error_event += on_market_data_error
            error_handler_registered = True

        _qualify_contracts(
            ib,
            validated,
            contracts=contracts,
            results=results,
            clock=clock,
            overall_deadline=overall_deadline,
            qualification_timeout=qualification_timeout,
            stock_factory=stock_factory,
            exchange=exchange,
            currency=currency,
        )
        contract_symbols.update(
            {id(contract): symbol for symbol, contract in contracts.items()}
        )

        attempt_wait = wait_budget / len(data_types) if data_types else 0.0
        for data_type in data_types:
            candidates = [
                symbol
                for symbol in validated
                if symbol in contracts and symbol not in results
            ]
            if not candidates:
                break
            if callable(setter):
                setter(data_type)
            attempt_contracts: dict[str, Any] = {}
            with _track_market_data_types(ib) if realtime_only else nullcontext() as confirmed_type:
                pending = _subscribe_symbols(
                    ib,
                    candidates,
                    contracts=contracts,
                    attempt_contracts=attempt_contracts,
                    results=results,
                    last_tickers=last_tickers,
                    last_market_data_types=last_market_data_types,
                    first_subscribed=first_subscribed,
                    clock=clock,
                    data_type=data_type,
                )
                try:
                    attempt_end = min(overall_deadline, clock() + attempt_wait)
                    _poll_pending_quotes(
                        ib,
                        pending,
                        results,
                        clock=clock,
                        poll_interval_seconds=poll_interval_seconds,
                        attempt_end=attempt_end,
                        confirmed_type=confirmed_type,
                    )
                    if realtime_only:
                        _reject_unconfirmed_quotes(
                            last_tickers, pending, results, confirmed_type, first_subscribed, clock,
                        )
                finally:
                    _cancel_contracts(ib, attempt_contracts)
                    pending.clear()

        _finalize_unresolved(
            validated,
            results,
            contracts=contracts,
            last_tickers=last_tickers,
            last_market_data_types=last_market_data_types,
            first_subscribed=first_subscribed,
            market_data_errors=market_data_errors,
            clock=clock,
            started=started,
        )
    finally:
        if callable(setter):
            try:
                setter(MARKET_DATA_TYPE_LIVE)
            except Exception:
                pass
        _restore_request_timeout(ib, original_request_timeout)
        if error_handler_registered:
            try:
                error_event -= on_market_data_error
            except Exception:
                pass
    return results


@contextmanager
def _track_market_data_types(ib: Any):
    """Observe callbacks on the dedicated paper client, keyed by subscription."""
    wrapper = getattr(ib, "wrapper", None)
    original = getattr(wrapper, "marketDataType", None)
    if not callable(original):
        yield lambda ticker: None
        return

    confirmed: dict[int, int] = {}

    def on_market_data_type(req_id: int, kind: int) -> None:
        original(req_id, kind)
        # A non-live report disqualifies this request even if it later switches.
        if req_id not in confirmed or kind != MARKET_DATA_TYPE_LIVE:
            confirmed[req_id] = kind

    def confirmed_type(ticker: Any) -> int | None:
        # ib_insync defaults Ticker.marketDataType to 1 before any callback.
        req_id = wrapper.ticker2ReqId["mktData"].get(ticker)
        return confirmed.get(req_id)

    wrapper.marketDataType = on_market_data_type
    try:
        yield confirmed_type
    finally:
        wrapper.marketDataType = original


def _reject_unconfirmed_quotes(tickers, pending, results, confirmed_type, first_subscribed, clock):
    # Recheck before cancellation in case a ready symbol was downgraded while
    # waiting for others. Never let a timeout fall back to a read-only snapshot.
    for symbol, ticker in tickers.items():
        if symbol in pending or confirmed_type(ticker) != MARKET_DATA_TYPE_LIVE:
            results[symbol] = _error_sample(
                symbol, "realtime_quote_required",
                latency_ms=_elapsed_ms(clock() - first_subscribed[symbol]),
            )


def _qualify_contracts(
    ib: Any,
    validated: tuple[str, ...],
    *,
    contracts: dict[str, Any],
    results: dict[str, QuoteSample],
    clock: Callable[[], float],
    overall_deadline: float,
    qualification_timeout: float,
    stock_factory: Callable[..., Any],
    exchange: str,
    currency: str,
) -> None:
    for symbol in validated:
        symbol_started = clock()
        remaining = overall_deadline - symbol_started
        if remaining <= 0:
            results[symbol] = _error_sample(
                symbol,
                "contract_qualification_timeout",
                latency_ms=_elapsed_ms(0.0),
            )
            continue
        timeout = (
            remaining
            if qualification_timeout <= 0
            else min(qualification_timeout, remaining)
        )
        _set_request_timeout(ib, timeout)
        try:
            contract = stock_factory(symbol, exchange, currency)
            qualified = ib.qualifyContracts(contract)
        except TimeoutError:
            results[symbol] = _error_sample(
                symbol,
                "contract_qualification_timeout",
                latency_ms=_elapsed_ms(clock() - symbol_started),
            )
            continue
        except Exception:
            results[symbol] = _error_sample(
                symbol,
                "quote_request_failed",
                latency_ms=_elapsed_ms(clock() - symbol_started),
            )
            continue
        resolved = _resolve_qualified_contract(qualified)
        if resolved is None:
            results[symbol] = _error_sample(
                symbol,
                "contract_unresolved",
                latency_ms=_elapsed_ms(clock() - symbol_started),
            )
            continue
        contracts[symbol] = resolved


def _resolve_qualified_contract(qualified: Any) -> Any:
    """Return the single qualified contract, or ``None``.

    The SDK returns an empty list for unknown/ambiguous contracts and can
    return several candidates for an ambiguous one.  There is deliberately no
    fallback to the raw request contract: subscribing an unresolved contract
    would report an unqualified symbol as an ordinary missing quote.
    """

    if not isinstance(qualified, (list, tuple)) or len(qualified) != 1:
        return None
    contract = qualified[0]
    return contract if contract is not None else None


def _subscribe_symbols(
    ib: Any,
    candidates: list[str],
    *,
    contracts: dict[str, Any],
    attempt_contracts: dict[str, Any],
    results: dict[str, QuoteSample],
    last_tickers: dict[str, Any],
    last_market_data_types: dict[str, int],
    first_subscribed: dict[str, float],
    clock: Callable[[], float],
    data_type: int,
) -> dict[str, _PendingQuote]:
    pending: dict[str, _PendingQuote] = {}
    for symbol in candidates:
        started = clock()
        try:
            ticker = ib.reqMktData(contracts[symbol], "", False, False)
        except Exception:
            results[symbol] = _error_sample(
                symbol,
                "quote_request_failed",
                latency_ms=_elapsed_ms(clock() - started),
                market_data_type=data_type,
            )
            continue
        subscribed_at = clock()
        try:
            ready = _ticker_is_usable(ticker)
        except Exception:
            ready = False
        attempt_contracts[symbol] = contracts[symbol]
        last_tickers[symbol] = ticker
        last_market_data_types[symbol] = data_type
        # A later market-data-type fallback reuses the first subscription time
        # so latency includes every earlier attempt, as unresolved rows do.
        first_subscribed_at = first_subscribed.setdefault(symbol, subscribed_at)
        pending[symbol] = _PendingQuote(
            contract=contracts[symbol],
            ticker=ticker,
            first_subscribed_at=first_subscribed_at,
            market_data_type=data_type,
            ready_at=subscribed_at if ready else None,
        )
    return pending


def _record_ready_quotes(
    pending: dict[str, _PendingQuote],
    results: dict[str, QuoteSample],
    *,
    clock: Callable[[], float],
) -> None:
    for symbol in tuple(pending):
        entry = pending[symbol]
        if entry.ready_at is None:
            continue
        try:
            results[symbol] = _sample_from_ticker(
                symbol,
                entry.ticker,
                entry.ready_at - entry.first_subscribed_at,
                entry.market_data_type,
            )
        except Exception:
            results[symbol] = _error_sample(
                symbol,
                "quote_read_failed",
                latency_ms=_elapsed_ms(entry.ready_at - entry.first_subscribed_at),
                market_data_type=entry.market_data_type,
            )
        del pending[symbol]


def _poll_pending_quotes(
    ib: Any,
    pending: dict[str, _PendingQuote],
    results: dict[str, QuoteSample],
    *,
    clock: Callable[[], float],
    poll_interval_seconds: float,
    attempt_end: float,
    confirmed_type: Callable[[Any], int | None] | None,
) -> None:
    if confirmed_type is None:
        _record_ready_quotes(pending, results, clock=clock)
    if not pending:
        return
    poll_interval = max(float(poll_interval_seconds), 0.0)
    remaining = max(attempt_end - clock(), 0.0)
    max_polls = (
        max(int(math.ceil(remaining / poll_interval)) + 1, 1)
        if poll_interval > 0
        else 1
    )
    for _ in range(max_polls):
        for symbol in tuple(pending):
            entry = pending[symbol]
            if confirmed_type is not None:
                if clock() > attempt_end:
                    return
                kind = confirmed_type(entry.ticker)
                if kind is None:
                    continue
                if kind != MARKET_DATA_TYPE_LIVE:
                    del pending[symbol]
                    continue
            try:
                usable = _ticker_is_usable(entry.ticker)
            except Exception:
                results[symbol] = _error_sample(
                    symbol,
                    "quote_read_failed",
                    latency_ms=_elapsed_ms(clock() - entry.first_subscribed_at),
                    market_data_type=entry.market_data_type,
                )
                del pending[symbol]
                continue
            if usable:
                results[symbol] = _sample_from_ticker(
                    symbol,
                    entry.ticker,
                    clock() - entry.first_subscribed_at,
                    entry.market_data_type,
                )
                del pending[symbol]
        if not pending:
            return
        now = clock()
        if now >= attempt_end or poll_interval <= 0:
            return
        sleep_for = min(poll_interval, max(attempt_end - now, 0.0))
        if sleep_for <= 0:
            return
        _wait_for_event_loop(ib, sleep_for)


def _wait_for_event_loop(ib: Any, seconds: float) -> None:
    """Wait without blocking the ib_insync event loop.

    ``IB.sleep`` pumps the asyncio loop (the QPK quote helper uses the same
    mechanism); ``IB.waitOnUpdate`` is the fallback.  ``time.sleep`` is never
    used here because it would prevent queued market-data updates from being
    delivered.
    """

    sleeper = getattr(ib, "sleep", None)
    if callable(sleeper):
        sleeper(seconds)
        return
    waiter = getattr(ib, "waitOnUpdate", None)
    if callable(waiter):
        waiter(timeout=seconds)
        return
    raise RuntimeError(
        "read-only quote sampling requires the client's sleep or waitOnUpdate hook"
    )


def _finalize_unresolved(
    validated: tuple[str, ...],
    results: dict[str, QuoteSample],
    *,
    contracts: dict[str, Any],
    last_tickers: dict[str, Any],
    last_market_data_types: dict[str, int],
    first_subscribed: dict[str, float],
    market_data_errors: dict[str, int],
    clock: Callable[[], float],
    started: float,
) -> None:
    for symbol in validated:
        if symbol in results:
            continue
        data_type = last_market_data_types.get(symbol)
        subscribed_at = first_subscribed.get(symbol, started)
        latency_ms = _elapsed_ms(clock() - subscribed_at)
        error_code = market_data_errors.get(symbol)
        if error_code is not None:
            results[symbol] = _error_sample(
                symbol,
                "market_data_error",
                latency_ms=latency_ms,
                market_data_type=data_type,
                error_code=error_code,
            )
            continue
        if symbol not in contracts:
            results[symbol] = _error_sample(
                symbol,
                "contract_unresolved",
                latency_ms=latency_ms,
            )
            continue
        ticker = last_tickers.get(symbol)
        if ticker is None:
            results[symbol] = QuoteSample(
                symbol=symbol,
                latency_ms=latency_ms,
                market_data_type=data_type,
            )
            continue
        try:
            results[symbol] = _sample_from_ticker(
                symbol,
                ticker,
                clock() - subscribed_at,
                data_type or MARKET_DATA_TYPE_LIVE,
            )
        except Exception:
            results[symbol] = _error_sample(
                symbol,
                "quote_read_failed",
                latency_ms=latency_ms,
                market_data_type=data_type,
            )


def _ticker_is_usable(ticker: Any) -> bool:
    bid = _coerce_price(getattr(ticker, "bid", None))
    ask = _coerce_price(getattr(ticker, "ask", None))
    return bid is not None and bid > 0 and ask is not None and ask > 0


def _sample_from_ticker(
    symbol: str,
    ticker: Any,
    elapsed_seconds: float,
    active_market_data_type: int | None,
) -> QuoteSample:
    return QuoteSample(
        symbol=symbol,
        bid=_coerce_price(getattr(ticker, "bid", None)),
        ask=_coerce_price(getattr(ticker, "ask", None)),
        last_update_time=_coerce_timestamp(getattr(ticker, "time", None)),
        latency_ms=_elapsed_ms(elapsed_seconds),
        market_data_type=(
            _coerce_market_data_type(getattr(ticker, "marketDataType", None))
            or active_market_data_type
        ),
    )


def _error_sample(
    symbol: str,
    error: str,
    *,
    latency_ms: float | None = None,
    market_data_type: int | None = None,
    error_code: int | None = None,
) -> QuoteSample:
    return QuoteSample(
        symbol=symbol,
        latency_ms=latency_ms,
        market_data_type=market_data_type,
        error=error,
        error_code=error_code,
    )


def _cancel_contracts(ib: Any, contracts: Mapping[str, Any]) -> None:
    cancel_market_data = getattr(ib, "cancelMktData", None)
    if not callable(cancel_market_data):
        return
    for contract in contracts.values():
        try:
            cancel_market_data(contract)
        except Exception:
            pass


def _set_request_timeout(ib: Any, timeout: float) -> None:
    try:
        ib.RequestTimeout = float(timeout)
    except Exception:
        pass


def _restore_request_timeout(ib: Any, original: Any) -> None:
    try:
        if original is _MISSING_ATTR:
            del ib.RequestTimeout
        else:
            ib.RequestTimeout = original
    except Exception:
        pass


def _capture_market_data_error(
    ib: Any,
    *,
    request_id: Any,
    error_code: Any,
    contract: Any,
    requested: set[str],
    contract_symbols: Mapping[int, str],
    results: Mapping[str, QuoteSample],
    errors: dict[str, int],
) -> None:
    try:
        code = int(error_code)
        numeric_request_id = int(request_id)
    except (TypeError, ValueError):
        return
    if _is_warning_error_code(code):
        return
    symbol = _market_data_error_symbol(
        ib, numeric_request_id, contract, contract_symbols
    )
    if symbol is None or symbol not in requested or symbol in results:
        return
    errors.setdefault(symbol, code)


def _is_warning_error_code(code: int) -> bool:
    return (
        code in _WARNING_ERROR_CODES
        or code in _CANCEL_ERROR_CODES
        or 2100 <= code < 2200
    )


def _market_data_error_symbol(
    ib: Any,
    request_id: int,
    contract: Any,
    contract_symbols: Mapping[int, str],
) -> str | None:
    symbol = contract_symbols.get(id(contract)) if contract is not None else None
    if symbol:
        return symbol
    wrapper = getattr(ib, "wrapper", None)
    mapping = getattr(wrapper, "_reqId2Contract", None)
    if isinstance(mapping, Mapping):
        mapped = mapping.get(request_id)
        symbol = contract_symbols.get(id(mapped)) if mapped is not None else None
        if symbol:
            return symbol
        mapped_symbol = str(getattr(mapped, "symbol", "") or "").strip().upper()
        if mapped_symbol:
            return mapped_symbol
    contract_symbol = str(getattr(contract, "symbol", "") or "").strip().upper()
    return contract_symbol or None


def _elapsed_ms(elapsed_seconds: float) -> float:
    return round(max(float(elapsed_seconds) * 1000.0, 0.0), 3)


def _empty_row(
    symbol: str,
    *,
    status: str,
    latency_ms: float,
    issue: str,
) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "status": status,
        "bid": None,
        "ask": None,
        "spread_bps": None,
        "last_update_time": None,
        "latency_ms": round(latency_ms, 3),
        "market_data_type": None,
        "market_data_error_code": None,
        "issues": [issue],
    }


def _quote_field(quote: Any, names: tuple[str, ...]) -> Any:
    for name in names:
        if isinstance(quote, Mapping):
            value = quote.get(name)
        else:
            value = getattr(quote, name, None)
        if value is not None:
            return value
    return None


def _coerce_price(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    return price if math.isfinite(price) else None


def _coerce_latency(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        latency = float(value)
    except (TypeError, ValueError):
        return None
    return max(latency, 0.0) if math.isfinite(latency) else None


def _coerce_market_data_type(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        market_data_type = int(value)
    except (TypeError, ValueError):
        return None
    return (
        market_data_type
        if market_data_type in _MARKET_DATA_TYPE_VALUES
        else None
    )


def _coerce_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        timestamp = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(float(value)) or float(value) <= 0:
            return None
        timestamp = datetime.fromtimestamp(float(value), tz=timezone.utc)
    elif isinstance(value, str):
        try:
            timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp


def _build_quote_row(
    symbol: str,
    quote: Any,
    *,
    reference_now: datetime,
    default_latency_ms: float,
    max_quote_age_seconds: float,
) -> dict[str, Any]:
    row = _empty_row(
        symbol,
        status="missing",
        latency_ms=default_latency_ms,
        issue="quote_missing",
    )
    if quote is None:
        return row

    _copy_quote_metadata(row, quote)
    if _copy_quote_error(row, quote):
        return row

    bid = _coerce_price(_quote_field(quote, ("bid_price", "bid")))
    ask = _coerce_price(_quote_field(quote, ("ask_price", "ask")))
    last_update_time = _coerce_timestamp(
        _quote_field(
            quote,
            ("last_update_time", "ticker_time", "time", "timestamp"),
        )
    )
    row["bid"] = bid
    row["ask"] = ask
    row["last_update_time"] = (
        last_update_time.isoformat() if last_update_time is not None else None
    )

    issues = _quote_price_issues(bid, ask, last_update_time)
    row["issues"] = issues
    if _quote_is_incomplete(bid, ask, last_update_time):
        return row

    mid = (bid + ask) / 2.0
    if mid <= 0:
        issues.append("mid_not_positive")
        return row

    row["spread_bps"] = round((ask - bid) / mid * 10_000.0, 4)
    row["status"] = _quote_status(
        issues,
        bid=bid,
        ask=ask,
        last_update_time=last_update_time,
        reference_now=reference_now,
        max_quote_age_seconds=max_quote_age_seconds,
    )
    return row


def _copy_quote_metadata(row: dict[str, Any], quote: Any) -> None:
    latency_ms = _coerce_latency(_quote_field(quote, ("latency_ms",)))
    if latency_ms is not None:
        row["latency_ms"] = round(latency_ms, 3)
    market_data_type = _coerce_market_data_type(
        _quote_field(quote, ("market_data_type", "marketDataType"))
    )
    if market_data_type is not None:
        row["market_data_type"] = market_data_type


def _copy_quote_error(row: dict[str, Any], quote: Any) -> bool:
    error = _quote_field(quote, ("error",))
    if not error:
        return False
    row["status"] = "error"
    row["issues"] = [str(error)]
    error_code = _quote_field(quote, ("error_code",))
    if error_code is not None:
        try:
            row["market_data_error_code"] = int(error_code)
        except (TypeError, ValueError):
            pass
    return True


def _quote_price_issues(
    bid: float | None,
    ask: float | None,
    last_update_time: datetime | None,
) -> list[str]:
    issues: list[str] = []
    if bid is None or ask is None:
        issues.append("quote_missing")
    else:
        if bid <= 0:
            issues.append("bid_not_positive")
        if ask <= 0:
            issues.append("ask_not_positive")
    if last_update_time is None:
        issues.append("last_update_time_missing")
    return issues


def _quote_is_incomplete(
    bid: float | None,
    ask: float | None,
    last_update_time: datetime | None,
) -> bool:
    return (
        bid is None
        or ask is None
        or bid <= 0
        or ask <= 0
        or last_update_time is None
    )


def _quote_status(
    issues: list[str],
    *,
    bid: float,
    ask: float,
    last_update_time: datetime,
    reference_now: datetime,
    max_quote_age_seconds: float,
) -> str:
    if (reference_now - last_update_time).total_seconds() > max_quote_age_seconds:
        issues.append("stale_quote")
    if ask < bid:
        issues.append("crossed_quote")
    if "stale_quote" in issues:
        return "stale"
    if "crossed_quote" in issues:
        return "crossed"
    return "ok"
