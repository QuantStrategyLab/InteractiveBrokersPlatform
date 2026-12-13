import ast
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from quant_platform_kit.common.live_continuity import runtime_target_fingerprint

import interactive_brokers_platform.application.http_routes as application_http_routes
import interactive_brokers_platform.application.quote_sampler_runtime as quote_sampler_runtime
from interactive_brokers_platform.application.quote_sampler import (
    DEFAULT_QUOTE_SAMPLE_SYMBOLS,
    DEFAULT_QUALIFICATION_TIMEOUT_SECONDS,
    FALLBACK_MARKET_DATA_TYPES,
    LIVE_GATEWAY_PORTS,
    MAX_QUOTE_AGE_SECONDS,
    MAX_QUOTE_SAMPLE_SYMBOLS,
    PAPER_GATEWAY_PORTS,
    QuoteSample,
    QuoteSampleValidationError,
    fetch_quote_samples,
    quote_sample_refusal,
    sample_quotes,
    validate_symbols,
)

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2024, 1, 2, 15, 30, tzinfo=timezone.utc)
PAPER_GROUP_CONFIG_JSON = json.dumps(
    {
        "groups": {
            "default": {
                "ib_gateway_instance_name": "127.0.0.1",
                "ib_gateway_mode": "paper",
                "ib_client_id": 1,
                "account_ids": ["U00000003"],
            }
        }
    }
)
LIVE_GROUP_CONFIG_JSON = json.dumps(
    {
        "groups": {
            "default": {
                "ib_gateway_instance_name": "127.0.0.1",
                "ib_gateway_mode": "live",
                "ib_client_id": 1,
                "account_ids": ["U00000003"],
            }
        }
    }
)
PAPER_TARGET_PAYLOAD = {
    "platform_id": "ibkr",
    "strategy_profile": "global_etf_rotation",
    "dry_run_only": True,
    "execution_mode": "paper",
}


def snapshot(
    bid,
    ask,
    *,
    last_update_time=NOW,
    latency_ms=None,
    error=None,
    error_code=None,
    market_data_type=3,
):
    payload = {
        "bid_price": bid,
        "ask_price": ask,
        "last_update_time": last_update_time,
        "latency_ms": latency_ms,
        "error": error,
        "error_code": error_code,
        "market_data_type": market_data_type,
    }
    return payload


def rows_by_symbol(payload):
    return {row["symbol"]: row for row in payload["quotes"]}


def paper_env(**overrides):
    values = {
        "IBKR_DRY_RUN_ONLY": "true",
        "RUNTIME_TARGET_ENABLED": "false",
        "IB_ACCOUNT_GROUP_CONFIG_JSON": PAPER_GROUP_CONFIG_JSON,
        "RUNTIME_TARGET_JSON": json.dumps(PAPER_TARGET_PAYLOAD),
        "IB_GATEWAY_INSTANCE_NAME": "127.0.0.1",
        "IB_GATEWAY_PORT": None,
    }
    values.update(overrides)
    return values


def paused_paper_target_json():
    base = dict(PAPER_TARGET_PAYLOAD)
    continuity = {
        "state": "PAUSED",
        "baseline_kind": "legacy_authorized",
        "baseline_id": "paused-baseline-1",
        "baseline_target_sha256": runtime_target_fingerprint(base),
        "captured_at": "2024-01-02",
    }
    payload = dict(base)
    payload["live_continuity"] = continuity
    return json.dumps(payload)


def guard_refusal(**overrides):
    values = {
        "dry_run_only": True,
        "runtime_target_enabled": False,
        "raw_runtime_target_enabled": False,
        "ib_gateway_mode": "paper",
        "ib_gateway_port": 4002,
        "runtime_target_execution_mode": "paper",
        "runtime_target_present": True,
    }
    values.update(overrides)
    return quote_sample_refusal(**values)


def forbid_connect(monkeypatch, module=None):
    calls = []

    def _forbidden(**kwargs):
        calls.append(kwargs)
        raise AssertionError("refused route must not open a Gateway session")

    monkeypatch.setattr(
        quote_sampler_runtime, "connect_read_only_quote_client", _forbidden
    )
    if module is not None:
        for name in ("connect_ib", "build_broker_adapters"):
            if hasattr(module, name):
                monkeypatch.setattr(module, name, _forbidden)
    return calls


class FakeErrorEvent:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def __isub__(self, handler):
        if handler in self.handlers:
            self.handlers.remove(handler)
        return self

    def emit(self, request_id, error_code, error_string, contract):
        for handler in tuple(self.handlers):
            handler(request_id, error_code, error_string, contract)


class FakeIB:
    def __init__(
        self,
        tickers=None,
        *,
        fail_symbols=(),
        fail_data_symbols=(),
        clock=None,
        market_data_errors=None,
        timeout_symbols=(),
    ):
        self.tickers = dict(tickers or {})
        self.fail_symbols = set(fail_symbols)
        self.fail_data_symbols = set(fail_data_symbols)
        self.timeout_symbols = set(timeout_symbols)
        self.clock = clock
        self.cancelled = []
        self.disconnected = False
        self.sleeps = []
        self.RequestTimeout = 0
        self.request_timeouts = []
        self.errorEvent = FakeErrorEvent()
        self.wrapper = SimpleNamespace(_reqId2Contract={})
        self.req_id_by_symbol = {}
        self._next_req_id = 100
        self.market_data_errors = dict(market_data_errors or {})

    def qualifyContracts(self, contract):
        self.request_timeouts.append(self.RequestTimeout)
        if contract.symbol in self.timeout_symbols:
            raise TimeoutError("synthetic qualification timeout")
        if contract.symbol in self.fail_symbols:
            raise RuntimeError("synthetic qualification failure")
        return [contract]

    def reqMktData(self, contract, *_args, **_kwargs):
        if contract.symbol in self.fail_data_symbols:
            raise RuntimeError("synthetic market data failure")
        self.req_id_by_symbol[contract.symbol] = self._next_req_id
        self.wrapper._reqId2Contract[self._next_req_id] = contract
        request_id = self._next_req_id
        self._next_req_id += 1
        error_code = self.market_data_errors.get(contract.symbol)
        if error_code is not None:
            self.errorEvent.emit(
                request_id, error_code, "synthetic async market data error", None
            )
        return self.tickers[contract.symbol]

    def cancelMktData(self, contract):
        self.cancelled.append(contract.symbol)

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        if self.clock is not None:
            self.clock.sleep(seconds)

    def disconnect(self):
        self.disconnected = True


class ReadyTicker:
    def __init__(
        self,
        clock,
        ready_at,
        bid,
        ask,
        *,
        last_update_time=NOW,
        market_data_type=1,
    ):
        self._clock = clock
        self._ready_at = ready_at
        self._bid = bid
        self._ask = ask
        self.time = last_update_time
        self.marketDataType = market_data_type

    @property
    def bid(self):
        return self._bid if self._clock() >= self._ready_at else None

    @property
    def ask(self):
        return self._ask if self._clock() >= self._ready_at else None


class FakeClock:
    def __init__(self):
        self.current = 0.0

    def __call__(self):
        return self.current

    def sleep(self, seconds):
        self.current += seconds


def test_default_symbols_cover_requested_sleeves_and_controls():
    assert DEFAULT_QUOTE_SAMPLE_SYMBOLS == (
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


def test_validate_symbols_accepts_dot_suffix_and_deduplicates():
    assert validate_symbols(("BRK.B", "QQQ", "QQQ")) == ("BRK.B", "QQQ")
    assert validate_symbols(symbol for symbol in ("QLD", "GLD")) == ("QLD", "GLD")


@pytest.mark.parametrize(
    "symbol",
    [
        "",
        "qqq",
        "Qqq",
        "TOOLONGSYMBOL",
        "QQQ!",
        " QQ Q ",
        ".QQQ",
        "QQQ.",
        "Q..Q",
        "QQQ1",
    ],
)
def test_validate_symbols_rejects_malformed_symbols(symbol):
    with pytest.raises(QuoteSampleValidationError):
        validate_symbols(("QQQ", symbol))


@pytest.mark.parametrize(
    "symbol",
    [" QQQ", "QQQ ", "QQQ\n", "QQ Q", "\tQQQ", "QQQ\x00", "QQQ\x7f"],
)
def test_validate_symbols_rejects_whitespace_and_control_characters(symbol):
    with pytest.raises(
        QuoteSampleValidationError,
        match="whitespace_or_control_characters",
    ):
        validate_symbols(("QQQ", symbol))


@pytest.mark.parametrize("symbols", [(), [], "QQQ", {"QQQ": "x"}, (1,)])
def test_validate_symbols_rejects_non_lists(symbols):
    with pytest.raises(QuoteSampleValidationError):
        validate_symbols(symbols)


def test_validate_symbols_rejects_too_many_symbols():
    too_many = [
        "A" + chr(65 + index // 26) + chr(65 + index % 26)
        for index in range(MAX_QUOTE_SAMPLE_SYMBOLS + 1)
    ]
    assert len(too_many) == MAX_QUOTE_SAMPLE_SYMBOLS + 1
    with pytest.raises(QuoteSampleValidationError):
        validate_symbols(too_many)


def test_quote_sample_refusal_matrix():
    assert guard_refusal() is None
    assert guard_refusal(dry_run_only=False) == (403, "dry_run_only_required")
    assert guard_refusal(raw_runtime_target_enabled=True) == (
        409,
        "runtime_target_enabled",
    )
    assert guard_refusal(runtime_target_enabled=True) == (
        409,
        "runtime_target_enabled",
    )
    assert guard_refusal(ib_gateway_mode="live") == (
        409,
        "paper_gateway_required",
    )
    assert guard_refusal(ib_gateway_mode="LIVE") == (
        409,
        "paper_gateway_required",
    )
    assert guard_refusal(ib_gateway_port=4001) == (
        409,
        "paper_gateway_port_required",
    )
    assert guard_refusal(ib_gateway_port=7496) == (
        409,
        "paper_gateway_port_required",
    )
    assert guard_refusal(ib_gateway_port=4011) == (
        409,
        "paper_gateway_port_required",
    )
    assert guard_refusal(ib_gateway_port=None) == (
        409,
        "paper_gateway_port_required",
    )
    assert guard_refusal(ib_gateway_port=7497) is None
    assert guard_refusal(runtime_target_present=False) == (
        409,
        "paper_runtime_target_required",
    )
    assert guard_refusal(runtime_target_execution_mode="live") == (
        409,
        "paper_runtime_target_required",
    )
    assert guard_refusal(ib_gateway_mode="paper") is None


def test_paper_and_live_port_constants_match_runtime_resolution():
    from interactive_brokers_platform.runtime_config_support import (
        resolve_ib_gateway_port,
    )

    assert resolve_ib_gateway_port(None, gateway_mode="paper") in PAPER_GATEWAY_PORTS
    assert resolve_ib_gateway_port(None, gateway_mode="live") in LIVE_GATEWAY_PORTS
    assert PAPER_GATEWAY_PORTS.isdisjoint(LIVE_GATEWAY_PORTS)


def test_spread_bps_is_relative_to_mid():
    payload = sample_quotes(
        ("QQQ",),
        quote_source=lambda _symbols: {
            "QQQ": snapshot(100.0, 101.0, latency_ms=12.5)
        },
        now=NOW,
        clock=lambda: 10.0,
    )

    row = payload["quotes"][0]
    assert row["status"] == "ok"
    assert row["bid"] == 100.0
    assert row["ask"] == 101.0
    assert row["spread_bps"] == pytest.approx((101.0 - 100.0) / 100.5 * 10_000.0)
    assert row["last_update_time"] == NOW.isoformat()
    assert row["latency_ms"] == 12.5


def test_default_latency_is_used_when_quote_has_no_per_symbol_latency():
    ticks = iter([5.0, 5.25])

    payload = sample_quotes(
        ("QQQ",),
        quote_source=lambda _symbols: {"QQQ": snapshot(100.0, 101.0)},
        now=NOW,
        clock=lambda: next(ticks),
    )

    assert payload["quotes"][0]["latency_ms"] == 250.0


def test_crossed_quote_is_reported_without_raising():
    payload = sample_quotes(
        ("QQQ",),
        quote_source=lambda _symbols: {"QQQ": snapshot(101.0, 100.0)},
        now=NOW,
        clock=lambda: 0.0,
    )

    row = payload["quotes"][0]
    assert row["status"] == "crossed"
    assert "crossed_quote" in row["issues"]
    assert row["spread_bps"] == pytest.approx(-1.0 / 100.5 * 10_000.0)


@pytest.mark.parametrize(
    ("quote", "issue"),
    [
        (None, "quote_missing"),
        (snapshot(0.0, 101.0), "bid_not_positive"),
        (snapshot(100.0, -1.0), "ask_not_positive"),
        (snapshot(None, 101.0), "quote_missing"),
    ],
)
def test_missing_or_non_positive_quotes_are_reported(quote, issue):
    payload = sample_quotes(
        ("QQQ",),
        quote_source=lambda _symbols: {} if quote is None else {"QQQ": quote},
        now=NOW,
        clock=lambda: 0.0,
    )

    row = payload["quotes"][0]
    assert row["status"] == "missing"
    assert issue in row["issues"]
    assert row["spread_bps"] is None


def test_stale_quote_is_reported_with_spread_still_computed():
    payload = sample_quotes(
        ("QQQ",),
        quote_source=lambda _symbols: {
            "QQQ": snapshot(
                100.0, 101.0, last_update_time=NOW - timedelta(hours=1)
            )
        },
        now=NOW,
        clock=lambda: 0.0,
    )

    row = payload["quotes"][0]
    assert row["status"] == "stale"
    assert "stale_quote" in row["issues"]
    assert row["spread_bps"] == pytest.approx(1.0 / 100.5 * 10_000.0)


def test_error_row_is_reported_without_aborting_other_symbols():
    quotes = {
        "QQQ": snapshot(100.0, 101.0),
        "GLD": QuoteSample(
            symbol="GLD", latency_ms=7.5, error="quote_request_failed"
        ),
    }

    payload = sample_quotes(
        ("QQQ", "GLD"),
        quote_source=lambda _symbols: quotes,
        now=NOW,
        clock=lambda: 0.0,
    )

    rows = rows_by_symbol(payload)
    assert rows["QQQ"]["status"] == "ok"
    assert rows["GLD"]["status"] == "error"
    assert rows["GLD"]["issues"] == ["quote_request_failed"]
    assert rows["GLD"]["latency_ms"] == 7.5
    assert rows["GLD"]["spread_bps"] is None


def test_mixed_quotes_never_abort_the_response():
    quotes = {
        "QQQ": snapshot(100.0, 101.0),
        "GLD": snapshot(101.0, 100.0),
        "SHY": snapshot(80.0, 80.1, last_update_time=NOW - timedelta(hours=1)),
    }

    payload = sample_quotes(
        ("QQQ", "GLD", "SHY", "IEF"),
        quote_source=lambda _symbols: quotes,
        now=NOW,
        clock=lambda: 0.0,
    )

    rows = rows_by_symbol(payload)
    assert payload["count"] == 4
    assert rows["QQQ"]["status"] == "ok"
    assert rows["GLD"]["status"] == "crossed"
    assert rows["SHY"]["status"] == "stale"
    assert rows["IEF"]["status"] == "missing"


def test_quote_source_returning_none_reports_every_symbol_missing():
    payload = sample_quotes(
        ("QLD", "QQQ"),
        quote_source=lambda _symbols: None,
        now=NOW,
        clock=lambda: 0.0,
    )

    assert [row["status"] for row in payload["quotes"]] == ["missing", "missing"]


def test_fetch_quote_samples_isolates_qualification_errors():
    fake_ib = FakeIB(
        {
            "QQQ": ReadyTicker(lambda: 0.0, 0.0, 100.0, 101.0),
            "IEF": ReadyTicker(lambda: 0.0, 0.0, None, None),
        },
        fail_symbols=("GLD",),
    )

    fetched = fetch_quote_samples(
        fake_ib, ("QQQ", "GLD", "IEF"), wait_seconds=0.0
    )
    payload = sample_quotes(
        ("QQQ", "GLD", "IEF"),
        quote_source=lambda _symbols: fetched,
        now=NOW,
        clock=lambda: 0.0,
    )

    rows = rows_by_symbol(payload)
    assert rows["QQQ"]["status"] == "ok"
    assert rows["GLD"]["status"] == "error"
    assert rows["GLD"]["issues"] == ["quote_request_failed"]
    assert rows["IEF"]["status"] == "missing"
    assert fake_ib.cancelled == ["QQQ", "IEF"]


def test_fetch_quote_samples_isolates_market_data_errors():
    fake_ib = FakeIB(
        {"QQQ": ReadyTicker(lambda: 0.0, 0.0, 100.0, 101.0)},
        fail_data_symbols=("GLD",),
    )

    fetched = fetch_quote_samples(
        fake_ib, ("QQQ", "GLD"), wait_seconds=0.0
    )
    payload = sample_quotes(
        ("QQQ", "GLD"),
        quote_source=lambda _symbols: fetched,
        now=NOW,
        clock=lambda: 0.0,
    )

    rows = rows_by_symbol(payload)
    assert rows["QQQ"]["status"] == "ok"
    assert rows["GLD"]["status"] == "error"
    assert rows["GLD"]["issues"] == ["quote_request_failed"]
    assert fake_ib.cancelled == ["QQQ"]


def test_fetch_uses_ticker_time_not_post_wait_clock_for_staleness():
    stale_time = NOW - timedelta(hours=1)
    fake_ib = FakeIB(
        {"QQQ": ReadyTicker(lambda: 0.0, 0.0, 100.0, 101.0, last_update_time=stale_time)}
    )

    fetched = fetch_quote_samples(fake_ib, ("QQQ",), wait_seconds=0.0)
    payload = sample_quotes(
        ("QQQ",),
        quote_source=lambda _symbols: fetched,
        now=NOW,
        clock=lambda: 0.0,
    )

    row = payload["quotes"][0]
    assert fetched["QQQ"].last_update_time == stale_time
    assert row["last_update_time"] == stale_time.isoformat()
    assert row["status"] == "stale"
    assert "stale_quote" in row["issues"]


def test_fetch_measures_request_to_first_quote_latency_per_symbol():
    clock = FakeClock()
    fake_ib = FakeIB(
        {
            "QQQ": ReadyTicker(clock, 0.0, 100.0, 101.0),
            "GLD": ReadyTicker(clock, 1.0, 200.0, 201.0),
            "IEF": ReadyTicker(clock, float("inf"), None, None),
        },
        clock=clock,
    )

    fetched = fetch_quote_samples(
        fake_ib,
        ("QQQ", "GLD", "IEF"),
        clock=clock,
        wait_seconds=3.0,
        poll_interval_seconds=0.5,
    )
    payload = sample_quotes(
        ("QQQ", "GLD", "IEF"),
        quote_source=lambda _symbols: fetched,
        now=NOW,
        clock=lambda: 0.0,
    )

    rows = rows_by_symbol(payload)
    assert rows["QQQ"]["status"] == "ok"
    assert rows["GLD"]["status"] == "ok"
    assert rows["IEF"]["status"] == "missing"
    assert rows["QQQ"]["latency_ms"] == 0.0
    assert rows["GLD"]["latency_ms"] == 1000.0
    assert rows["IEF"]["latency_ms"] == 3000.0


class QueuedUpdateTicker:
    def __init__(self):
        self.bid = None
        self.ask = None
        self.time = NOW
        self.marketDataType = 3

    def deliver(self):
        self.bid = 100.0
        self.ask = 101.0


class EventLoopIB(FakeIB):
    """Fake client whose queued quote is only delivered by ``ib.sleep``."""

    def __init__(self):
        ticker = QueuedUpdateTicker()
        super().__init__({"QQQ": ticker})
        self.ticker = ticker

    def sleep(self, seconds):
        super().sleep(seconds)
        self.ticker.deliver()


def test_fetch_polls_with_ib_sleep_and_never_blocks_with_time_sleep(monkeypatch):
    def forbidden_time_sleep(*_args, **_kwargs):
        raise AssertionError("time.sleep would block the ib_insync event loop")

    monkeypatch.setattr(time, "sleep", forbidden_time_sleep)
    fake_ib = EventLoopIB()

    fetched = fetch_quote_samples(
        fake_ib,
        ("QQQ",),
        wait_seconds=0.5,
        poll_interval_seconds=0.05,
    )

    assert fake_ib.sleeps
    assert fetched["QQQ"].bid == 100.0
    assert fetched["QQQ"].ask == 101.0
    assert fetched["QQQ"].error is None


def test_quote_sampler_module_never_calls_time_sleep():
    module_path = (
        ROOT
        / "src"
        / "interactive_brokers_platform"
        / "application"
        / "quote_sampler.py"
    )
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    time_sleep_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr == "sleep"
        and isinstance(node.value, ast.Name)
        and node.value.id == "time"
    ]

    assert time_sleep_calls == []


def test_fetch_bounds_qualification_timeout_and_restores_the_client_value():
    clock = FakeClock()
    fake_ib = FakeIB(
        {
            "QQQ": ReadyTicker(clock, 0.0, 100.0, 101.0),
            "GLD": ReadyTicker(clock, 0.0, 200.0, 201.0),
        },
        clock=clock,
    )

    fetched = fetch_quote_samples(
        fake_ib,
        ("QQQ", "GLD"),
        clock=clock,
        wait_seconds=3.0,
    )

    assert fetched["QQQ"].error is None
    assert fetched["GLD"].error is None
    assert len(fake_ib.request_timeouts) == 2
    assert all(
        0.0 < timeout <= DEFAULT_QUALIFICATION_TIMEOUT_SECONDS
        for timeout in fake_ib.request_timeouts
    )
    assert fake_ib.RequestTimeout == 0


def test_hung_qualification_yields_error_for_that_symbol_only():
    clock = FakeClock()
    fake_ib = FakeIB(
        {"QQQ": ReadyTicker(clock, 0.0, 100.0, 101.0)},
        clock=clock,
        timeout_symbols=("GLD",),
    )

    fetched = fetch_quote_samples(
        fake_ib, ("QQQ", "GLD"), clock=clock, wait_seconds=0.0
    )

    assert fetched["QQQ"].error is None
    assert fetched["QQQ"].bid == 100.0
    assert fetched["GLD"].error == "contract_qualification_timeout"
    assert "GLD" not in fake_ib.req_id_by_symbol


class UnresolvedQualificationIB(FakeIB):
    def qualifyContracts(self, contract):
        if contract.symbol == "GLD":
            return []
        if contract.symbol == "IEF":
            return [contract, contract]
        return super().qualifyContracts(contract)


def test_empty_or_ambiguous_qualification_is_contract_unresolved():
    clock = FakeClock()
    fake_ib = UnresolvedQualificationIB(
        {"QQQ": ReadyTicker(clock, 0.0, 100.0, 101.0)},
        clock=clock,
    )

    fetched = fetch_quote_samples(
        fake_ib, ("QQQ", "GLD", "IEF"), clock=clock, wait_seconds=0.0
    )

    assert fetched["QQQ"].error is None
    assert fetched["GLD"].error == "contract_unresolved"
    assert fetched["IEF"].error == "contract_unresolved"
    # No fallback to the raw, unresolved contract.
    assert set(fake_ib.req_id_by_symbol) == {"QQQ"}
    assert fake_ib.cancelled == ["QQQ"]


def test_latency_is_measured_from_each_subscribe_and_all_subscribes_precede_poll():
    clock = FakeClock()
    events = []

    class SlowQualificationIB(FakeIB):
        def qualifyContracts(self, contract):
            events.append(("qualify", contract.symbol))
            if contract.symbol == "GLD":
                clock.current += 2.0
            return super().qualifyContracts(contract)

        def reqMktData(self, contract, *_args, **_kwargs):
            events.append(("subscribe", contract.symbol))
            return super().reqMktData(contract, *_args, **_kwargs)

        def sleep(self, seconds):
            events.append(("sleep", seconds))
            super().sleep(seconds)

    fake_ib = SlowQualificationIB(
        {
            "QQQ": ReadyTicker(clock, 0.0, 100.0, 101.0),
            "GLD": ReadyTicker(clock, 0.0, 200.0, 201.0),
            "IEF": ReadyTicker(clock, float("inf"), None, None),
        },
        clock=clock,
    )

    fetched = fetch_quote_samples(
        fake_ib,
        ("QQQ", "GLD", "IEF"),
        clock=clock,
        wait_seconds=3.0,
        poll_interval_seconds=0.25,
    )

    assert fetched["QQQ"].latency_ms == 0.0
    assert fetched["GLD"].latency_ms == 0.0
    assert fetched["IEF"].error is None
    assert fetched["IEF"].bid is None
    subscribe_positions = [
        index for index, event in enumerate(events) if event[0] == "subscribe"
    ]
    sleep_positions = [
        index for index, event in enumerate(events) if event[0] == "sleep"
    ]
    assert len(subscribe_positions) == 3
    assert sleep_positions
    assert max(subscribe_positions) < min(sleep_positions)


class MarketDataTypeIB(FakeIB):
    def __init__(self, clock, usable_types):
        super().__init__({}, clock=clock)
        self.clock = clock
        self.usable_types = set(usable_types)
        self.set_types = []
        self.active_type = None
        self.subscriptions = []

    def reqMarketDataType(self, market_data_type):
        self.set_types.append(market_data_type)
        self.active_type = market_data_type

    def reqMktData(self, contract, *_args, **_kwargs):
        self.subscriptions.append((contract.symbol, self.active_type))
        if self.active_type in self.usable_types:
            ticker = ReadyTicker(
                self.clock,
                self.clock(),
                100.0,
                101.0,
                market_data_type=self.active_type,
            )
        else:
            ticker = ReadyTicker(
                self.clock,
                float("inf"),
                None,
                None,
                market_data_type=self.active_type,
            )
        self.tickers[contract.symbol] = ticker
        return super().reqMktData(contract, *_args, **_kwargs)


@pytest.mark.parametrize(
    "reported_type, ask", [(None, 100.01), (1, 100.01), (1, None), (2, 100.01), (3, 100.01), (4, 100.01)]
)
def test_realtime_waits_for_own_sdk_type_callback(monkeypatch, reported_type, ask):
    from ib_insync import IB, Ticker

    ib = IB()
    clock = FakeClock()
    cancelled = []
    original = ib.wrapper.marketDataType
    monkeypatch.setattr(ib, "qualifyContracts", lambda contract: [contract])
    monkeypatch.setattr(ib.client, "getReqId", lambda: 81)
    monkeypatch.setattr(ib.client, "reqMarketDataType", lambda kind: None)
    monkeypatch.setattr(ib.client, "cancelMktData", cancelled.append)

    def subscribe(req_id, *_args):
        ticker = ib.wrapper.reqId2Ticker[req_id]
        assert isinstance(ticker, Ticker) and ticker.marketDataType == 1
        ticker.bid, ticker.ask, ticker.time = 100.0, ask, NOW

    def sleep(seconds):
        clock.sleep(seconds)
        if clock() == 0.05:
            ib.wrapper.marketDataType(80, 1)  # Unrelated request.
        elif clock() == 0.1 and reported_type is not None:
            ib.client.decoder.interpret(["58", "1", "81", str(reported_type)])

    monkeypatch.setattr(ib.client, "reqMktData", subscribe)
    monkeypatch.setattr(ib, "sleep", sleep)
    sample = fetch_quote_samples(
        ib, ("QQQ",), clock=clock, realtime_only=True, wait_seconds=0.2,
    )["QQQ"]
    assert cancelled == [81]
    assert ib.wrapper.marketDataType == original
    if reported_type == 1 and ask is not None:
        assert sample.error is None and sample.market_data_type == 1
        assert sample.latency_ms == 100
    else:
        assert sample.error == "realtime_quote_required"
        if reported_type is None or ask is None:
            assert clock() == 0.2


def test_realtime_only_does_not_infer_missing_ticker_type_from_request():
    clock = FakeClock()
    ib = MarketDataTypeIB(clock, {1, 3})
    request = ib.reqMktData

    def missing_type(*args):
        ticker = request(*args)
        ticker.marketDataType = None
        return ticker

    ib.reqMktData = missing_type
    samples = fetch_quote_samples(ib, ("QQQ",), clock=clock, realtime_only=True)
    assert ib.subscriptions == [("QQQ", 1)]
    assert samples["QQQ"].error == "realtime_quote_required"


def test_delayed_market_data_fallback_matches_dry_run_helper_and_reports_type():
    clock = FakeClock()
    fake_ib = MarketDataTypeIB(clock, {3})

    fetched = fetch_quote_samples(
        fake_ib,
        ("QQQ",),
        clock=clock,
        wait_seconds=1.0,
        poll_interval_seconds=0.1,
    )
    payload = sample_quotes(
        ("QQQ",),
        quote_source=lambda _symbols: fetched,
        now=NOW,
        clock=lambda: 0.0,
    )

    assert FALLBACK_MARKET_DATA_TYPES[0] == 3
    assert fake_ib.set_types == [3, 1]
    assert fake_ib.subscriptions == [("QQQ", 3)]
    assert payload["quotes"][0]["status"] == "ok"
    assert payload["quotes"][0]["market_data_type"] == 3


def test_frozen_market_data_fallback_reports_the_serving_type():
    clock = FakeClock()
    fake_ib = MarketDataTypeIB(clock, {4})

    fetched = fetch_quote_samples(
        fake_ib,
        ("QQQ",),
        clock=clock,
        wait_seconds=1.0,
        poll_interval_seconds=0.1,
    )
    payload = sample_quotes(
        ("QQQ",),
        quote_source=lambda _symbols: fetched,
        now=NOW,
        clock=lambda: 0.0,
    )

    assert fake_ib.set_types == [3, 4, 1]
    assert fake_ib.subscriptions == [("QQQ", 3), ("QQQ", 4)]
    row = payload["quotes"][0]
    assert row["status"] == "ok"
    assert row["market_data_type"] == 4


def test_latency_includes_earlier_market_data_type_attempts():
    clock = FakeClock()
    fake_ib = MarketDataTypeIB(clock, {4})

    fetched = fetch_quote_samples(
        fake_ib,
        ("QQQ",),
        clock=clock,
        wait_seconds=3.0,
        poll_interval_seconds=0.25,
    )
    payload = sample_quotes(
        ("QQQ",),
        quote_source=lambda _symbols: fetched,
        now=NOW,
        clock=lambda: 0.0,
    )

    # The empty delayed attempt consumes its full 750 ms window before the
    # delayed-frozen subscription returns an immediately usable quote.
    assert fake_ib.set_types == [3, 4, 1]
    assert fake_ib.subscriptions == [("QQQ", 3), ("QQQ", 4)]
    row = payload["quotes"][0]
    assert row["status"] == "ok"
    assert row["market_data_type"] == 4
    assert row["latency_ms"] == 750.0
    assert fetched["QQQ"].latency_ms == 750.0


def test_market_data_type_is_reset_to_live_after_exhausting_the_fallback():
    clock = FakeClock()
    fake_ib = MarketDataTypeIB(clock, set())

    fetched = fetch_quote_samples(
        fake_ib,
        ("QQQ",),
        clock=clock,
        wait_seconds=1.0,
        poll_interval_seconds=0.1,
    )
    payload = sample_quotes(
        ("QQQ",),
        quote_source=lambda _symbols: fetched,
        now=NOW,
        clock=lambda: 0.0,
    )

    assert fake_ib.set_types == [3, 4, 1, 2, 1]
    assert payload["quotes"][0]["status"] == "missing"
    assert payload["quotes"][0]["market_data_type"] == 2


def test_async_market_data_error_is_mapped_to_the_matching_row_by_req_id():
    clock = FakeClock()
    fake_ib = FakeIB(
        {
            "QQQ": ReadyTicker(clock, 0.0, 100.0, 101.0),
            "GLD": ReadyTicker(clock, 0.0, None, None),
        },
        clock=clock,
        market_data_errors={"GLD": 10168},
    )

    fetched = fetch_quote_samples(
        fake_ib, ("QQQ", "GLD"), clock=clock, wait_seconds=0.0
    )
    payload = sample_quotes(
        ("QQQ", "GLD"),
        quote_source=lambda _symbols: fetched,
        now=NOW,
        clock=lambda: 0.0,
    )

    rows = rows_by_symbol(payload)
    assert rows["QQQ"]["status"] == "ok"
    assert rows["GLD"]["status"] == "error"
    assert rows["GLD"]["issues"] == ["market_data_error"]
    assert rows["GLD"]["market_data_error_code"] == 10168


def test_warning_error_event_does_not_turn_a_missing_quote_into_an_error():
    clock = FakeClock()
    fake_ib = FakeIB(
        {"QQQ": ReadyTicker(clock, 0.0, None, None)},
        clock=clock,
        market_data_errors={"QQQ": 10167},
    )

    fetched = fetch_quote_samples(
        fake_ib, ("QQQ",), clock=clock, wait_seconds=0.0
    )
    payload = sample_quotes(
        ("QQQ",),
        quote_source=lambda _symbols: fetched,
        now=NOW,
        clock=lambda: 0.0,
    )

    assert fetched["QQQ"].error is None
    assert payload["quotes"][0]["status"] == "missing"


def test_last_update_time_field_is_reported_without_exchange_timestamp_claim():
    payload = sample_quotes(
        ("QQQ",),
        quote_source=lambda _symbols: {
            "QQQ": snapshot(100.0, 101.0, last_update_time=NOW)
        },
        now=NOW,
        clock=lambda: 0.0,
    )

    row = payload["quotes"][0]
    assert row["last_update_time"] == NOW.isoformat()
    assert "quote_timestamp" not in row


def test_narrow_connect_uses_only_readonly_flag():
    observed = {}
    events = []
    fake_ib = object()

    def fake_connect(host, port, client_id, **kwargs):
        observed["args"] = (host, port, client_id)
        observed["kwargs"] = kwargs
        return fake_ib

    result = quote_sampler_runtime.connect_read_only_quote_client(
        host="127.0.0.1",
        port=4002,
        client_id=1,
        timeout=7,
        ensure_event_loop_fn=lambda: events.append("loop"),
        connect_ib_fn=fake_connect,
    )

    assert result is fake_ib
    assert events == ["loop"]
    assert observed["args"] == ("127.0.0.1", 4002, 1)
    assert observed["kwargs"] == {"timeout": 7, "readonly": True}
    assert "validate_trading_permissions" not in observed["kwargs"]


def test_route_refuses_when_dry_run_is_disabled(strategy_module_factory, monkeypatch):
    module = strategy_module_factory(
        IBKR_DRY_RUN_ONLY="false",
        RUNTIME_TARGET_ENABLED="false",
        IB_ACCOUNT_GROUP_CONFIG_JSON=PAPER_GROUP_CONFIG_JSON,
    )
    calls = forbid_connect(monkeypatch, module)

    response = module.app.test_client().post("/quote-sample", json={})

    assert response.status_code == 403
    assert response.get_json() == {
        "status": "refused",
        "reason": "dry_run_only_required",
    }
    assert calls == []


def test_route_refuses_live_gateway_config_without_connecting(
    strategy_module_factory, monkeypatch
):
    module = strategy_module_factory(
        IBKR_DRY_RUN_ONLY="true",
        RUNTIME_TARGET_ENABLED="false",
        IB_ACCOUNT_GROUP_CONFIG_JSON=LIVE_GROUP_CONFIG_JSON,
        RUNTIME_TARGET_JSON=json.dumps(PAPER_TARGET_PAYLOAD),
    )
    assert module.RUNTIME_SETTINGS.ib_gateway_mode == "live"
    calls = forbid_connect(monkeypatch, module)

    response = module.app.test_client().post("/quote-sample", json={})

    assert response.status_code == 409
    assert response.get_json() == {
        "status": "refused",
        "reason": "paper_gateway_required",
    }
    assert calls == []


@pytest.mark.parametrize("port", [4001, 7496])
def test_route_refuses_paper_mode_live_port_without_connecting(
    strategy_module_factory, monkeypatch, port
):
    module = strategy_module_factory(
        **paper_env(IB_GATEWAY_PORT=str(port))
    )
    assert module.RUNTIME_SETTINGS.ib_gateway_mode == "paper"
    assert module.IB_PORT == port
    calls = forbid_connect(monkeypatch, module)

    response = module.app.test_client().post("/quote-sample", json={})

    assert response.status_code == 409
    assert response.get_json() == {
        "status": "refused",
        "reason": "paper_gateway_port_required",
    }
    assert calls == []


def test_route_refuses_raw_runtime_target_enabled_even_when_paused(
    strategy_module_factory, monkeypatch
):
    module = strategy_module_factory(
        **paper_env(
            RUNTIME_TARGET_ENABLED="true",
            RUNTIME_TARGET_JSON=paused_paper_target_json(),
        )
    )
    assert module.RUNTIME_SETTINGS.runtime_target.live_continuity.state == "PAUSED"
    assert module.RUNTIME_SETTINGS.runtime_target_enabled is False
    calls = forbid_connect(monkeypatch, module)

    response = module.app.test_client().post("/quote-sample", json={})

    assert response.status_code == 409
    assert response.get_json() == {
        "status": "refused",
        "reason": "runtime_target_enabled",
    }
    assert calls == []


def test_route_refuses_non_paper_runtime_target_without_connecting(
    strategy_module_factory, monkeypatch
):
    live_target = dict(PAPER_TARGET_PAYLOAD)
    live_target["dry_run_only"] = False
    live_target["execution_mode"] = "live"
    module = strategy_module_factory(
        IBKR_DRY_RUN_ONLY="true",
        RUNTIME_TARGET_ENABLED="false",
        IB_ACCOUNT_GROUP_CONFIG_JSON=PAPER_GROUP_CONFIG_JSON,
        RUNTIME_TARGET_JSON=json.dumps(live_target),
    )
    assert module.RUNTIME_SETTINGS.runtime_target.execution_mode == "live"
    calls = forbid_connect(monkeypatch, module)

    response = module.app.test_client().post("/quote-sample", json={})

    assert response.status_code == 409
    assert response.get_json() == {
        "status": "refused",
        "reason": "paper_runtime_target_required",
    }
    assert calls == []


@pytest.mark.parametrize(
    "body",
    [
        {"symbols": "QQQ"},
        {"symbols": []},
        {"symbols": ["qqq"]},
        {"symbols": ["TOOLONGSYMBOL"]},
        {"symbols": [" QQQ"]},
        {"symbols": ["QQQ\n"]},
        {"symbols": ["QQQ\x00"]},
        {
            "symbols": [
                "A" + chr(65 + index // 26) + chr(65 + index % 26)
                for index in range(31)
            ]
        },
    ],
)
def test_route_rejects_invalid_symbols_before_connecting(
    strategy_module_factory, monkeypatch, body
):
    module = strategy_module_factory(**paper_env())
    calls = forbid_connect(monkeypatch, module)

    response = module.app.test_client().post("/quote-sample", json=body)

    assert response.status_code == 400
    assert response.get_json()["status"] == "rejected"
    assert calls == []


def test_route_rejects_invalid_json_before_connecting(
    strategy_module_factory, monkeypatch
):
    module = strategy_module_factory(**paper_env())
    calls = forbid_connect(monkeypatch, module)

    response = module.app.test_client().post(
        "/quote-sample", data="{", content_type="application/json"
    )

    assert response.status_code == 400
    assert calls == []


def test_route_returns_quote_rows_and_disconnects(
    strategy_module_factory, monkeypatch
):
    module = strategy_module_factory(**paper_env())
    fake_ib = FakeIB()
    observed = {}

    def fake_connect(**kwargs):
        observed.update(kwargs)
        return fake_ib

    def fake_fetch(ib, symbols, **_kwargs):
        observed["ib"] = ib
        observed["symbols"] = tuple(symbols)
        current = datetime.now(timezone.utc)
        return {
            "QQQ": snapshot(100.0, 101.0, last_update_time=current),
            "GLD": snapshot(200.0, 200.0, last_update_time=current),
        }

    monkeypatch.setattr(
        quote_sampler_runtime, "connect_read_only_quote_client", fake_connect
    )
    monkeypatch.setattr(application_http_routes, "fetch_quote_samples", fake_fetch)

    response = module.app.test_client().post(
        "/quote-sample", json={"symbols": ["QQQ", "GLD"]}
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert observed["ib"] is fake_ib
    assert observed["symbols"] == ("QQQ", "GLD")
    assert observed["port"] == 4002
    assert observed["client_id"] == 1
    assert "validate_trading_permissions" not in observed
    rows = rows_by_symbol(payload)
    assert rows["QQQ"]["status"] == "ok"
    assert rows["QQQ"]["spread_bps"] == pytest.approx(1.0 / 100.5 * 10_000.0)
    assert rows["GLD"]["spread_bps"] == 0.0
    assert fake_ib.disconnected is True


def test_route_isolates_one_symbol_failure_from_the_rest(
    strategy_module_factory, monkeypatch
):
    module = strategy_module_factory(**paper_env())
    fake_ib = FakeIB(
        {
            "QQQ": ReadyTicker(
                lambda: 0.0,
                0.0,
                100.0,
                101.0,
                last_update_time=datetime.now(timezone.utc),
            )
        },
        fail_symbols=("GLD",),
    )
    monkeypatch.setattr(
        quote_sampler_runtime,
        "connect_read_only_quote_client",
        lambda **_kwargs: fake_ib,
    )

    response = module.app.test_client().post(
        "/quote-sample", json={"symbols": ["QQQ", "GLD"]}
    )

    assert response.status_code == 200
    rows = rows_by_symbol(response.get_json())
    assert rows["QQQ"]["status"] == "ok"
    assert rows["GLD"]["status"] == "error"
    assert rows["GLD"]["issues"] == ["quote_request_failed"]
    assert fake_ib.disconnected is True


def test_route_marks_hour_old_ticker_quote_stale(
    strategy_module_factory, monkeypatch
):
    module = strategy_module_factory(**paper_env())
    fake_ib = FakeIB(
        {
            "QQQ": ReadyTicker(
                lambda: 0.0,
                0.0,
                100.0,
                101.0,
                last_update_time=datetime.now(timezone.utc) - timedelta(hours=1),
            )
        }
    )
    monkeypatch.setattr(
        quote_sampler_runtime,
        "connect_read_only_quote_client",
        lambda **_kwargs: fake_ib,
    )

    response = module.app.test_client().post(
        "/quote-sample", json={"symbols": ["QQQ"]}
    )

    assert response.status_code == 200
    row = response.get_json()["quotes"][0]
    assert row["status"] == "stale"
    assert "stale_quote" in row["issues"]


def test_route_uses_default_symbols_without_a_body(
    strategy_module_factory, monkeypatch
):
    module = strategy_module_factory(**paper_env())
    observed = {}

    class QuietIB:
        def disconnect(self):
            return None

    def fake_fetch(_ib, symbols, **_kwargs):
        observed["symbols"] = tuple(symbols)
        return {}

    monkeypatch.setattr(
        quote_sampler_runtime,
        "connect_read_only_quote_client",
        lambda **_kwargs: QuietIB(),
    )
    monkeypatch.setattr(application_http_routes, "fetch_quote_samples", fake_fetch)

    response = module.app.test_client().post("/quote-sample")

    assert response.status_code == 200
    assert observed["symbols"] == DEFAULT_QUOTE_SAMPLE_SYMBOLS
    assert all(row["status"] == "missing" for row in response.get_json()["quotes"])


def test_route_returns_503_and_disconnects_when_quote_source_fails(
    strategy_module_factory, monkeypatch
):
    module = strategy_module_factory(**paper_env())
    fake_ib = FakeIB()
    monkeypatch.setattr(
        quote_sampler_runtime,
        "connect_read_only_quote_client",
        lambda **_kwargs: fake_ib,
    )
    monkeypatch.setattr(
        application_http_routes,
        "fetch_quote_samples",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("broker down")
        ),
    )

    response = module.app.test_client().post("/quote-sample", json={})

    assert response.status_code == 503
    assert response.get_json()["status"] == "error"
    assert fake_ib.disconnected is True


def test_route_connect_path_never_reaches_admission_or_execution(
    strategy_module_factory, monkeypatch
):
    module = strategy_module_factory(**paper_env())
    calls = []

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("execution or admission path was reached")

    import interactive_brokers_platform.application.paper_execution_admission as admission
    import interactive_brokers_platform.application.paper_execution_command_consumer as consumer
    import interactive_brokers_platform.runtime_wiring as wiring

    monkeypatch.setattr(
        admission, "resolve_paper_execution_admission_enabled", spy
    )
    monkeypatch.setattr(
        wiring, "resolve_paper_execution_admission_enabled", spy
    )
    monkeypatch.setattr(wiring, "build_broker_adapters", spy)
    monkeypatch.setattr(
        consumer, "consume_due_paper_execution_commands", spy
    )
    for name in (
        "connect_ib",
        "build_broker_adapters",
        "resolve_paper_execution_admission_enabled",
        "consume_due_paper_execution_commands",
        "submit_market_order_intent",
        "execute_rebalance",
    ):
        if hasattr(module, name):
            monkeypatch.setattr(module, name, spy)

    fake_ib = FakeIB()
    monkeypatch.setattr(
        quote_sampler_runtime,
        "connect_read_only_quote_client",
        lambda **_kwargs: fake_ib,
    )
    monkeypatch.setattr(
        application_http_routes,
        "fetch_quote_samples",
        lambda *_args, **_kwargs: {
            "QQQ": snapshot(
                100.0, 101.0, last_update_time=datetime.now(timezone.utc)
            )
        },
    )

    response = module.app.test_client().post("/quote-sample", json={})

    assert response.status_code == 200
    assert calls == []
    assert fake_ib.disconnected is True


def test_route_is_post_only(strategy_module):
    response = strategy_module.app.test_client().get("/quote-sample")

    assert response.status_code == 405


def test_quote_sampler_modules_have_no_order_or_execution_imports():
    module_paths = (
        ROOT
        / "src"
        / "interactive_brokers_platform"
        / "application"
        / "quote_sampler.py",
        ROOT
        / "src"
        / "interactive_brokers_platform"
        / "application"
        / "quote_sampler_runtime.py",
    )
    forbidden = ("order", "execution", "submit", "liquidat", "command_consumer")
    for module_path in module_paths:
        tree = ast.parse(module_path.read_text(encoding="utf-8"))
        imported = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.append(node.module or "")

        assert imported, f"expected imports in {module_path.name}"
        for module_name in imported:
            lowered = module_name.lower()
            assert not any(
                token in lowered for token in forbidden
            ), f"{module_path.name}: {module_name}"


def test_route_sampler_path_has_no_execution_calls_or_imports():
    module_path = (
        ROOT
        / "src"
        / "interactive_brokers_platform"
        / "application"
        / "http_routes.py"
    )
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    sampler_function_names = {
        "_quote_sample_json",
        "_resolve_quote_sample_guard",
        "_quote_sample_requested_symbols",
        "_handle_quote_sample",
    }
    sampler_functions = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name in sampler_function_names
    ]
    assert {node.name for node in sampler_functions} == sampler_function_names

    referenced_names = set()
    imported_modules = set()
    for function in sampler_functions:
        for node in ast.walk(function):
            if isinstance(node, ast.Name):
                referenced_names.add(node.id)
            elif isinstance(node, ast.Attribute):
                referenced_names.add(node.attr)
            elif isinstance(node, ast.Import):
                imported_modules.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported_modules.add(node.module or "")

    forbidden_names = {
        "connect_ib",
        "build_broker_adapters",
        "resolve_paper_execution_admission_enabled",
        "consume_due_paper_execution_commands",
        "submit_market_order_intent",
        "execute_rebalance",
        "placeOrder",
        "whatIfOrder",
        "reqMktData",
        "qualifyContracts",
        "cancelMktData",
    }
    assert not (referenced_names & forbidden_names)
    for module_name in imported_modules:
        lowered = module_name.lower()
        assert not any(
            token in lowered
            for token in ("order", "execution", "command_consumer", "settlement")
        ), module_name
    assert "connect_read_only_quote_client" in referenced_names
    assert "fetch_quote_samples" in referenced_names

    module_imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            module_imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module_imports.append(node.module or "")
    for module_name in module_imports:
        lowered = module_name.lower()
        assert not any(
            token in lowered
            for token in (
                "order",
                "execution",
                "command_consumer",
                "settlement",
                "paper_liquidation",
            )
        ), module_name
