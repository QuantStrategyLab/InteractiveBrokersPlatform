"""Offline slow-input, replay and book-only admission regressions."""

from collections import Counter
from dataclasses import replace
from datetime import date, timedelta
import json
from unittest.mock import Mock

import pytest
from quant_platform_kit.common.execution_state import AccountSubmissionSession

from interactive_brokers_platform.application import ibkr_flex_source as flex
from interactive_brokers_platform.application import v2_pilot_live_factory as factory
from interactive_brokers_platform.application import v2_pilot_quotes as quotes
from interactive_brokers_platform.application import v2_pilot_signal_inputs as history
from interactive_brokers_platform.application.v2_pilot_flex import flex_readers
from interactive_brokers_platform.application.v2_pilot_registration import register
from interactive_brokers_platform.application.v2_pilot_route_auth import public_summary
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
from tests.pilot_live_support import repeat_quotes
from tests.test_ibkr_flex_source import PENDING, REFERENCE, SEND
from tests.test_v2_pilot_day_roll import NEXT, _harness, _next, _saved
from tests.test_v2_pilot_facts import DAY
from tests.test_v2_pilot_flex import ACCOUNT, END, SECRETS, START, _session, _xml
from tests.test_v2_pilot_per_call import _call, _fill_buy, _three_symbols
from tests.test_v2_pilot_quotes import BID, EVENTS, LAST, NOW, T, TYPES, Session, _attach_streams, _read
from tests.test_v2_pilot_registration import _cap, approve
from tests.test_v2_pilot_requote import _tick


@pytest.fixture(autouse=True)
def isolate_pacing(monkeypatch):
    monkeypatch.setattr(quotes, "_last_request", {})


def _run(pilot, paper):
    return run_pilot_rehearsal(signal_date=DAY, runtime=pilot.runtime) if paper else pilot.run()


def _responses(monkeypatch, *bodies):
    client = _session(monkeypatch)
    client.bodies = iter(bodies)
    return client


def _assert_download(client, polls):
    assert [endpoint for endpoint, _ in client.calls] == ["SendRequest"] + ["GetStatement"] * polls
    assert all(params["q"] == REFERENCE for _, params in client.calls[1:])


@pytest.mark.parametrize("paper", [True, False])
def test_activity_pending_then_one_report_for_all_snapshots(monkeypatch, paper):
    p = _three_symbols(monkeypatch, paper=paper)
    client = _responses(monkeypatch, SEND, PENDING, p.runtime.read_flex().content)

    def advance(seconds):
        # Keep the original control revision and update time throughout this call.
        p.ib.now += timedelta(seconds=seconds)
        p.quote = replace(p.quote, event_time=p.ib.now)

    sleep = Mock(side_effect=advance)
    activity, _ = flex_readers(p.ns.account_id, SECRETS, sleep=sleep, monotonic=p.runtime.monotonic)
    p.runtime = replace(p.runtime, read_flex=activity, sleep=lambda _: None)
    collect = factory.collect_pilot_facts
    reports = []

    def observe(**kwargs):
        reports.append(kwargs["flex_report"])
        snapshot = collect(**kwargs)
        return replace(snapshot, unreported=("synthetic",)) if len(reports) <= 2 else snapshot

    open_quotes = factory.PilotRuntime.open_quotes

    def open_after_report(runtime, limits, live=None):
        _assert_download(client, 2)
        return open_quotes(runtime, limits, live)

    monkeypatch.setattr(factory.PilotRuntime, "open_quotes", open_after_report)
    monkeypatch.setattr(factory, "collect_pilot_facts", observe)
    _call(p, 1, smoke=True)
    assert [c.args for c in sleep.call_args_list] == [(7,)] * 2
    _assert_download(client, 2)
    assert len(reports) == 5 and all(report is reports[0] for report in reports)


@pytest.mark.parametrize("paper", [True, False])
def test_persistent_1019_leaves_guard_and_lease_free_for_next_call(monkeypatch, paper):
    p = _three_symbols(monkeypatch, paper=paper)
    p.runtime = replace(p.runtime, max_observation_gap=timedelta(seconds=420))
    p.seed_baseline()
    before = _cap(p), _saved(p), p.risk.session.read_state(), p.ib.refreshes
    original = p.runtime.read_flex()
    client = _responses(monkeypatch, SEND, *([PENDING] * 12))
    sleep = Mock(side_effect=lambda seconds: _tick(p, seconds))
    activity, _ = flex_readers(p.ns.account_id, SECRETS, sleep=sleep, monotonic=p.runtime.monotonic)
    p.runtime = replace(p.runtime, read_flex=activity)
    with monkeypatch.context() as patch:
        opened = Mock(side_effect=AssertionError("quotes opened"))
        patch.setattr(factory.PilotRuntime, "open_quotes", opened)
        result = _run(p, paper)
        opened.assert_not_called()
    assert result.status == "blocked" and result.reasons == result.evidence.alerts == ("PILOT_FLEX_UNAVAILABLE",)
    assert public_summary(result)["reasons"] == ["PILOT_FLEX_UNAVAILABLE"]
    polls = sleep.call_count
    _assert_download(client, polls)
    assert 1 < polls <= 8 and {c.args for c in sleep.call_args_list} == {(7,)}
    assert before == (_cap(p), _saved(p), p.risk.session.read_state(), p.ib.refreshes)
    state = p.risk.read_state()
    assert not state.review_required and not state.last_gap_at and not p.ib.writes
    assert json.loads(p.objects[p.runtime.lease_state])["state"] == "released"
    _responses(monkeypatch, SEND, original.content)
    _tick(p, 300 - 7 * polls)  # The next scheduled call.

    def advance(seconds):
        # The control must not change while this call waits.
        p.ib.now += timedelta(seconds=seconds)
        p.quote = replace(p.quote, event_time=p.ib.now)

    sleep.side_effect = advance
    _call(p, 1, smoke=True)


@pytest.mark.parametrize("confirmation", [False, True])
def test_other_provider_errors_stop_immediately(monkeypatch, confirmation):
    client = _responses(monkeypatch, SEND, PENDING.replace(b"1019", b"1018"))
    sleep = Mock()
    activity, confirmations = flex_readers(ACCOUNT, SECRETS, sleep=sleep)
    with pytest.raises(flex.FlexSourceError) as exc:
        confirmations(START, END) if confirmation else activity()
    assert exc.value.safe_diagnostic["provider_error_code"] == "1018"
    _assert_download(client, 1)
    sleep.assert_called_once_with(7)


@pytest.mark.parametrize("paper", [True, False])
def test_registration_and_ten_second_roll_without_prints(monkeypatch, paper):
    p = _harness(monkeypatch, paper)
    p.quote = replace(p.quote, trade_time=None, trade_price=None)
    approve(p)
    assert register(p.runtime).status == "completed"
    _next(p)
    p.quote = replace(p.quote, trade_time=None)
    xml = _xml().replace(ACCOUNT, p.ns.account_id).replace("20261208", "20261209").replace("20261207", "20261208")
    client = _responses(monkeypatch, SEND, PENDING, PENDING, xml.encode())
    start = p.ib.now

    def sleep(seconds):
        assert seconds == 7
        p.ib.now += timedelta(seconds=seconds)
        p.quote = replace(p.quote, event_time=p.ib.now)

    _, confirmations = flex_readers(p.ns.account_id, SECRETS, sleep=sleep, monotonic=p.runtime.monotonic)
    activity = Mock(wraps=p.runtime.read_flex)
    p.runtime = replace(p.runtime, read_flex=activity, read_trade_confirmations=confirmations)
    result = _run(p, paper)
    assert result.status == "completed", result.reasons
    assert p.ib.now >= start + timedelta(seconds=10)
    activity.assert_called_once_with()
    _assert_download(client, 3)
    assert _saved(p)[0].baseline.trade_date == NEXT and not p.ib.writes
    assert json.loads(p.objects[p.runtime.lease_state])["state"] == "released"


@pytest.mark.parametrize("paper", [True, False])
@pytest.mark.parametrize("stamp,bid,reason", [
    (T, 49.99, None), (T, 49.80, "PILOT_QUOTE_SPREAD"),
    (T, 51, "PILOT_QUOTE_UNAVAILABLE"), (T - 11, 49.99, "PILOT_QUOTE_TIME"),
])
def test_qndx_book_without_print(monkeypatch, paper, stamp, bid, reason):
    open_quotes = factory.PilotRuntime.open_quotes
    p = _three_symbols(monkeypatch, paper=paper)
    monkeypatch.setattr(factory.PilotRuntime, "open_quotes", open_quotes)
    session = _attach_streams(p)
    session.events.extend((method, req + 2, *fields) for method, req, *fields in EVENTS)
    # The last contract is QNDX. Only its book and live confirmations arrive.
    session.events.extend((method, req + 4, *fields) for method, req, *fields in [
        *TYPES, (*BID[:2], stamp, bid, *BID[4:]),
    ])
    repeat_quotes(monkeypatch, p, session)
    result = _run(p, paper)
    if reason:
        assert result.status == "blocked" and result.reasons == (reason,)
        assert not p.ib.writes
    else:
        assert result.status == "completed" and len(p.ib.writes) == 1
        assert p.runtime.quote_evidence.report({})["streams"]["QNDX"]["trade_time"] is None
        assert p.ib.waitOnUpdate.call_count == 2


@pytest.mark.parametrize("tick,value", [
    (77.0, "bad"), (True, "bad"), (77, None), (77, -1), (77, float(T)), (77, T),
    (77, "0;1;1000;0;0;true"), (77, "NaN;1;1000;0;0;true"),
    (77, "50;1;-1;0;0;true"), (77, "50;1;bad;0;0;true"),
])
def test_malformed_print_is_not_a_book_error(tick, value):
    ib = Session()
    ib.events = [*TYPES, ("tickString", LAST, tick, value), BID]
    quote = _read(ib)
    assert quote.ask == 50 and quote.trade_price is quote.trade_time is None
    ib.check_cleanup()


def test_heartbeat_uses_book_time_without_waiting_for_a_trade():
    from tests.test_v2_pilot_quotes import LIMITS

    ib, evidence = Session(), quotes.QuoteEvidence()
    ib.events = [*TYPES, BID]
    with quotes.build_quote_reader(ib, limits=LIMITS, source="feed", evidence=evidence) as read:
        assert read("QLD").trade_time is None
        heartbeat = evidence.heartbeat(NOW)
        assert heartbeat["status"] == "ok"
        ib.wrapper.tickString(LAST, 77, f"50;1;{(T - 300) * 1000};1;50;true")
        assert read("QLD").trade_time == NOW - timedelta(seconds=300)
        assert evidence.heartbeat(NOW) == heartbeat


def test_only_successful_immutable_history_is_memoized_per_day(monkeypatch):
    history.signal_inputs.cache_clear()
    monkeypatch.setenv("TIINGO_API_KEY", "synthetic")
    first, second = date(2026, 12, 1), date(2027, 1, 4)
    prices = dict.fromkeys(history.sessions(first) + history.sessions(second), 100.0)
    fetch = Mock(side_effect=[TimeoutError(), *([prices] * 16)])
    monkeypatch.setattr(history, "_prices", fetch)
    try:
        with pytest.raises(TimeoutError):
            history.signal_inputs(first)
        for day in (first, second):
            monthly, spy = history.signal_inputs(day)
            with pytest.raises(TypeError):
                monthly["SPY"] = ()
            with pytest.raises(TypeError):
                monthly["SPY"][0] = 2
            with pytest.raises(TypeError):
                spy[0] = 3
            assert history.signal_inputs(day) == (monthly, spy)
        assert fetch.call_count == 17
    finally:
        history.signal_inputs.cache_clear()


@pytest.mark.parametrize("paper", [True, False])
def test_replays_read_each_event_and_receipt_once_per_call(monkeypatch, paper):
    p = _three_symbols(monkeypatch, paper=paper)
    for i in range(4):
        _call(p, 1, smoke=i == 0)
        _fill_buy(p)
    _call(p, 0)
    events = {uri for uri in p.objects if "/account_submissions/" in uri}
    receipts = {uri for uri in p.objects if "/ibkr_order_settlement/" in uri}
    assert events and receipts
    reads = Mock(wraps=p.objects.read_text)
    authority = Mock(wraps=p.objects.read_text_versioned)
    listings = Mock(wraps=p.objects.list)
    hashes = Mock(wraps=AccountSubmissionSession._event_hash)
    monkeypatch.setattr(p.objects, "read_text", reads)
    monkeypatch.setattr(p.objects, "read_text_versioned", authority)
    monkeypatch.setattr(p.objects, "list", listings)
    monkeypatch.setattr(AccountSubmissionSession, "_event_hash", staticmethod(hashes))
    keys = p.runtime.read_order_keys

    def replay():
        first = keys()
        assert len(first) == 4 and keys() == first
        return first

    p.runtime = replace(p.runtime, read_order_keys=replay)
    for _ in range(2):
        reads.reset_mock()
        authority.reset_mock()
        listings.reset_mock()
        hashes.reset_mock()
        result = _run(p, paper)
        assert result.status == "completed" and len(p.ib.writes) == 4
        counts = Counter(c.args[0] for c in reads.call_args_list)
        assert {uri: counts[uri] for uri in events | receipts} == dict.fromkeys(events | receipts, 1)
        assert sum("/account_writer_ownership/" in c.args[0] for c in authority.call_args_list) > 1
        assert sum(c.args[0] == p.runtime.lease_state for c in authority.call_args_list) > 1
        scans = [c.args[0] for c in listings.call_args_list]
        assert sum("/ibkr_order_settlement/" in uri for uri in scans) >= 2
        replays = sum("/account_submissions/" in uri for uri in scans)
        assert replays > 2 and hashes.call_count == len(events) * replays
