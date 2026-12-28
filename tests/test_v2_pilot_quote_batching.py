"""Verify batched tick-by-tick subscriptions stay within IBKR retail stream limits."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from unittest.mock import Mock

from ib_insync import Stock
import pytest

from interactive_brokers_platform.application import v2_pilot_quotes
from interactive_brokers_platform.application.v2_pilot_quotes import build_quote_reader
from tests.test_v2_pilot_quotes import HOOKS, LIMITS, Session, T


@pytest.fixture(autouse=True)
def isolate_pacing(monkeypatch):
    monkeypatch.setattr(v2_pilot_quotes, "_last_request", {})


@pytest.mark.parametrize("trend", [False, True])
def test_universe_batches_tick_by_tick_streams_at_most_four(trend):
    symbols = ["GLDM", "IEF", "QLD", "QNDX", "SCHD", "SHY", "SPYM", "XLK"]
    if trend:
        symbols.insert(0, "DBMF")
    universe = {
        sym: {"signal_symbol": sym, "con_id": 1000 + i, "primary_exchange": "ARCA"}
        for i, sym in enumerate(symbols)
    }
    limits = replace(LIMITS, allowed_symbols=frozenset(symbols), execution_universe=universe)
    ib = Session()
    next_id = iter(range(100, 200))
    ib.client.getReqId.side_effect = lambda: next(next_id)
    active_tbt: set[int] = set()
    peak_tbt = 0
    batch_sizes = []
    pending_reqs: list[tuple[str, int]] = []

    def req_tbt(req_id, contract, *_):
        nonlocal peak_tbt
        active_tbt.add(req_id)
        peak_tbt = max(peak_tbt, len(active_tbt))
        pending_reqs.append(("tbt", req_id))

    def cancel_tbt(req_id):
        active_tbt.discard(req_id)

    def req_mkt(req_id, contract, *_):
        pending_reqs.append(("mkt", req_id))

    ib.client.reqTickByTickData.side_effect = req_tbt
    ib.client.cancelTickByTickData.side_effect = cancel_tbt
    ib.client.reqMktData.side_effect = req_mkt
    ib.qualifyContracts.side_effect = lambda s: [
        Stock(s.symbol, "SMART", "USD", conId=s.conId, primaryExchange=s.primaryExchange)
    ]

    def wait_update(*, timeout):
        assert 0 < timeout <= ib.RequestTimeout
        if not pending_reqs:
            return False
        batch_sizes.append(len(active_tbt))
        batch = list(pending_reqs)
        pending_reqs.clear()
        for kind, req_id in batch:
            ib.wrapper.marketDataType(req_id, 1)
            if kind == "tbt":
                ib.wrapper.tickByTickBidAsk(req_id, T - 2, 49.99, 50.0, 1, 1, None)
            else:
                ib.wrapper.tickString(req_id, 77, f"50;1;{(T - 3) * 1000};100;50;true")
        return True

    ib.waitOnUpdate = Mock(side_effect=wait_update)
    with build_quote_reader(ib, limits=limits, source="feed") as read:
        for sym in symbols:
            quote = read(sym)
            assert quote.symbol == sym and quote.ask == Decimal(50)
        # L1 does not update the broker-stamped book or extend its lifetime.
        first_mkt_id = ib.client.reqMktData.call_args_list[0].args[0]
        ib.wrapper.priceSizeTick(first_mkt_id, 2, 50.05, 1)
        assert read(symbols[0]).ask == Decimal(50)
        assert read(symbols[0]).event_time.timestamp() == T - 2
    assert batch_sizes == ([4, 4, 1] if trend else [4, 4])
    assert peak_tbt == 4
    assert not active_tbt
    assert ib.client.reqTickByTickData.call_count == len(symbols)
    assert ib.client.cancelTickByTickData.call_count == len(symbols)
    assert ib.client.reqMktData.call_count == len(symbols)
    assert ib.client.cancelMktData.call_count == len(symbols)
    assert ib.original == tuple(getattr(ib.wrapper, name) for name in HOOKS)


def test_early_pacing_wake_is_bounded_and_refuses(monkeypatch):
    from tests.pilot_live_support import Harness, PilotRuntime
    from tests.test_v2_pilot_quotes import _attach_streams

    open_quotes = PilotRuntime.open_quotes
    p = Harness(monkeypatch)
    p.initialize()
    monkeypatch.setattr(PilotRuntime, "open_quotes", open_quotes)
    session = _attach_streams(p)
    monkeypatch.setattr(v2_pilot_quotes, "time", Mock(monotonic=p.runtime.monotonic))
    sleep = Mock()
    p.runtime = replace(p.runtime, sleep=sleep)
    result = p.run()
    assert result.reasons == ("PILOT_QUOTE_PACING",) and not p.ib.writes
    sleep.assert_called_once_with(15)
    session.client.reqTickByTickData.assert_called_once()
    session.client.cancelTickByTickData.assert_called_once()
