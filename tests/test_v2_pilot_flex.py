"""Synthetic trade confirmations through the normal Flex request and collection ports."""

from dataclasses import replace
from datetime import datetime
from decimal import Decimal

import pytest

from interactive_brokers_platform.application import ibkr_flex_source as flex
from interactive_brokers_platform.application import v2_pilot_flex
from interactive_brokers_platform.application.v2_pilot_baseline import REVIEW, load
from interactive_brokers_platform.application.v2_pilot_coverage import TradeConfirmation
from interactive_brokers_platform.application.v2_pilot_facts import _ET
from interactive_brokers_platform.application.v2_pilot_flex import (
    ACTIVITY, CONFIRMATIONS, TOKEN, flex_readers,
)
from interactive_brokers_platform.application.v2_pilot_registration import register
from interactive_brokers_platform.application.v2_pilot_wiring_config import PilotWiringError
from tests.pilot_outcome_support import _broker_book
from tests.test_ibkr_flex_source import PENDING, SEND, Session
from tests.test_v2_pilot_config import ACCOUNT
from tests.test_v2_pilot_day_roll import _harness, _next, _pilot, _report, _trade
from tests.test_v2_pilot_facts import report
from tests.test_v2_pilot_registration import approve

SECRETS = {TOKEN: "synthetic-private", ACTIVITY: "123", CONFIRMATIONS: "456"}
START = datetime(2026, 12, 7, 16, tzinfo=_ET)
END = datetime(2026, 12, 8, tzinfo=_ET)
ROW = f'''<TradeConfirm accountId="{ACCOUNT}" levelOfDetail="EXECUTION" execID="synthetic"
    symbol="QLD" assetCategory="STK" currency="USD" buySell="SELL" quantity="-2" price="49.9"
    commission="-0.25" commissionCurrency="USD" tradeDate="20261208" dateTime="20261207;210000"/>'''


def _xml(rows=""):
    return f'''<FlexQueryResponse type="TC"><FlexStatements count="1">
      <FlexStatement accountId="{ACCOUNT}" fromDate="20261207" toDate="20261208"
        whenGenerated="20261208;094500" status="Final"><TradeConfirms>{rows}</TradeConfirms>
      </FlexStatement></FlexStatements></FlexQueryResponse>'''


def _session(monkeypatch, *xml):
    session = Session(*[payload for doc in xml for payload in (SEND, doc)])
    monkeypatch.setattr(session, "close", lambda: None, raising=False)
    monkeypatch.setattr(flex.requests, "Session", lambda: session)
    return session


@pytest.mark.parametrize("key", SECRETS)
@pytest.mark.parametrize("bad", [None, "", " ", " private", "private\n", "1 2"])
def test_no_secret_fallback_or_logging(key, bad):
    env = SECRETS.copy()
    if bad is None:
        del env[key]
    else:
        env[key] = bad
    with pytest.raises(PilotWiringError) as exc:
        flex_readers(ACCOUNT, env)
    assert "private" not in str(exc.value) and exc.value.field == key


@pytest.mark.parametrize("bad", ["１２", "abc", "0123", "-1", "0"])
def test_distinct_numeric_query(bad):
    with pytest.raises(PilotWiringError):
        flex_readers(ACCOUNT, SECRETS | {CONFIRMATIONS: bad})


def test_independent_queries_and_overnight_execution_time(monkeypatch):
    midnight = ROW.replace('execID="synthetic"', 'execID="old"').replace("20261207;210000", "20261208;000000")
    client = _session(monkeypatch, report().content, _xml(midnight + ROW).encode(), _xml().encode())
    activity, confirmations = flex_readers(ACCOUNT, SECRETS)
    assert activity().content == report().content
    evidence = confirmations(START, END)
    assert evidence.account_id == ACCOUNT and evidence.coverage_start == START.replace(hour=0)
    assert evidence.coverage_end == END.replace(hour=9, minute=45)
    assert len(evidence.rows) == 2 and evidence.rows[0].execution_time == END
    assert evidence.rows[1] == TradeConfirmation(
        "synthetic", ACCOUNT, "QLD", "SELL", Decimal(-2), Decimal("49.9"), Decimal("-0.25"),
        START.replace(hour=21), END.date(),
    )
    assert confirmations(START, END).rows == ()
    assert client.calls[0][1]["q"] == SECRETS[ACTIVITY]
    assert client.calls[2][1] == dict(t=SECRETS[TOKEN], q=SECRETS[CONFIRMATIONS], fd="20261207", td="20261208", v="3")


@pytest.mark.parametrize("first,start", [("20261206", "20261206"), ("20261225", "20261224")])
def test_a_statement_of_a_weekday_holiday_is_read_again_up_to_the_last_session(monkeypatch, first, start):
    holiday = report(end="20261225").content.replace(b"20261206", first.encode())
    session = report(end="20261224").content
    client = _session(monkeypatch, holiday, session)
    assert flex_readers(ACCOUNT, SECRETS)[0]().content == session
    asked = [params for endpoint, params in client.calls if endpoint == "SendRequest"]
    assert "td" not in asked[0] and (asked[1]["fd"], asked[1]["td"]) == (start, "20261224")


@pytest.mark.parametrize("old,new", [
    ('type="TC"', 'type="AF"'), ('status="Final"', 'status="Final" complete="false"'),
    ('Final', 'Pending'), ('Final', 'Partial'), ('Final', 'Success'),
    ('count="1"', 'count="2"'), ('<TradeConfirms>', '<TradeConfirms count="2">'),
    ('<TradeConfirms>', '<TradeConfirms partial="true">'), ('TradeConfirms', 'Trades'),
    ('fromDate="20261207"', 'fromDate="20261208"'), ('toDate="20261208"', 'toDate="20261207"'),
    ("20261208;094500", "20261207;235959"), (ACCOUNT, "foreign"), ("EXECUTION", "ORDER"),
    ('execID="synthetic"', ''), ('symbol="QLD"', 'symbol=""'), ('SELL', 'BUY'),
    ('quantity="-2"', 'quantity="0"'), ('price="49.9"', 'price="NaN"'),
    ('commission="-0.25"', ''), ('USD', 'EUR'), ('20261207;210000', '20261207;190000'),
    ('tradeDate="20261208"', 'tradeDate="20261209"'), ('<TradeConfirm ', '<TradeConfirm notes="Ca" '),
    (ROW, ROW + ROW), (ROW, ROW.replace(ACCOUNT, "foreign")), (ROW, '<Other/>'),
    ("</FlexStatement>", "</FlexStatement><FlexStatement/>"),
])
def test_incomplete_or_inconsistent_report(monkeypatch, old, new):
    _session(monkeypatch, _xml(ROW).replace(old, new).encode())
    with pytest.raises(ValueError, match=REVIEW):
        flex_readers(ACCOUNT, SECRETS)[1](START, END)


def test_activity_scope_and_pending_handle(monkeypatch):
    client = _session(monkeypatch, report().content.replace(ACCOUNT.encode(), b"foreign"), PENDING)
    clock = iter((0, 0, 59))
    activity, confirmations = flex_readers(ACCOUNT, SECRETS, monotonic=lambda: next(clock))
    with pytest.raises(flex.FlexSourceError):
        activity()
    with pytest.raises(flex.FlexReportPending):
        confirmations(START, END)
    assert len(client.calls) == 4


def test_requests_stay_within_the_token_limits(monkeypatch):
    now, sent = [0.0], []

    def sleep(seconds):
        now[0] += seconds

    client = _session(monkeypatch, report().content, _xml().encode())
    bodies = [SEND, PENDING, PENDING, PENDING, report().content, SEND, PENDING, _xml().encode()]
    client.bodies = iter(bodies)
    get = client.get
    monkeypatch.setattr(client, "get", lambda *a, **kw: (sent.append(now[0]), get(*a, **kw))[1])
    monkeypatch.setattr(v2_pilot_flex, "_sleep", sleep)
    activity, confirmations = flex_readers(ACCOUNT, SECRETS, monotonic=lambda: now[0])
    assert activity().content == report().content
    confirmations(START, END)
    assert len(sent) == len(bodies)
    assert all(b - a >= 1 for a, b in zip(sent, sent[1:]))
    assert all(sum(start <= t < start + 60 for t in sent) <= 10 for start in sent)
    assert [endpoint for endpoint, _ in client.calls].count("SendRequest") == 2


def test_a_report_that_stays_pending_stops_within_the_limits(monkeypatch):
    now, sent = [0.0], []
    client = _session(monkeypatch)
    client.bodies = iter([SEND] + [PENDING] * 20)
    get = client.get
    monkeypatch.setattr(client, "get", lambda *a, **kw: (sent.append(now[0]), get(*a, **kw))[1])
    monkeypatch.setattr(v2_pilot_flex, "_sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    with pytest.raises(flex.FlexReportPending):
        flex_readers(ACCOUNT, SECRETS, monotonic=lambda: now[0])[0]()
    assert now[0] <= 60 and len(sent) <= 10


@pytest.mark.parametrize("code", ["1012", "1013", "1018", "1020"])
def test_a_refusal_is_final_and_logs_only_the_code(monkeypatch, caplog, code):
    client = _session(monkeypatch)
    client.bodies = iter([SEND, PENDING.replace(b"1019", code.encode())])
    with pytest.raises(flex.FlexSourceError):
        flex_readers(ACCOUNT, SECRETS)[0]()
    line, = [m for m in caplog.messages if m.startswith("pilot_flex_failed")]
    assert "report=activity error=FlexSourceError" in line and f'"provider_error_code": "{code}"' in line
    for private in (ACCOUNT, *SECRETS.values(), "synthetic-private-message"):
        assert private not in line


@pytest.mark.parametrize("roll", [True, False])
@pytest.mark.parametrize("fault", ["none", "partial", "pending", "overnight", "after-midnight"])
def test_gap_reader_required_before_registration_and_roll_cas(monkeypatch, roll, fault):
    p = _pilot(monkeypatch) if roll else _harness(monkeypatch)
    if roll:
        _next(p)
    else:
        approve(p)
    xml = _xml(ROW if fault in ("overnight", "after-midnight") else "").replace(ACCOUNT, p.ns.account_id)
    if fault == "after-midnight":
        xml = xml.replace("20261207;210000", "20261208;001000")
    if roll:
        xml = xml.replace("20261208", "20261209").replace("20261207", "20261208")
    if fault == "partial":
        xml = xml.replace("Final", "Partial")
    _session(monkeypatch, PENDING if fault == "pending" else xml.encode())
    clock = iter((0, 59))
    confirmations = flex_readers(p.ns.account_id, SECRETS, monotonic=lambda: next(clock))[1]
    p.runtime = replace(p.runtime, read_trade_confirmations=confirmations)
    before = load(p.ns.baseline_state)
    result = p.run() if roll else register(p.runtime)
    if fault == "none":
        assert result.status == "completed", result.reasons
        assert load(p.ns.baseline_state) != before
    else:
        assert result.reasons == (REVIEW,) and load(p.ns.baseline_state) == before
    assert not p.ib.writes


@pytest.mark.parametrize("change", [b'type="TC"', b'type="AF" status="Partial"', b'type="AF" pending="true"'])
def test_activity_rejects_wrong_or_incomplete_report(monkeypatch, change):
    _session(monkeypatch, report().content.replace(b'type="AF"', change))
    with pytest.raises(ValueError, match=REVIEW):
        flex_readers(ACCOUNT, SECRETS)[0]()


@pytest.mark.parametrize("tag", [
    "FlexStatement", "AccountInformation", "StmtFunds", "CashTransactions", "CorporateActions",
    "Trades", "OpenPositions", "EquitySummaryInBase", "CashReport",
])
def test_activity_rejects_explicit_provisional_status(monkeypatch, tag):
    p = _harness(monkeypatch)
    xml = _report(p).content.replace(f'<{tag} status="Final"'.encode(), f'<{tag} status="Provisional"'.encode())
    _session(monkeypatch, xml)
    with pytest.raises(ValueError, match=REVIEW):
        flex_readers(p.ns.account_id, SECRETS)[0]()


def test_live_ibkr_tcf_and_omitted_status_attributes_accepted(monkeypatch):
    p = _harness(monkeypatch)
    live_act = _report(p).content.replace(b' status="Final"', b"")
    live_tc = _xml(ROW).replace(ACCOUNT, p.ns.account_id).replace('type="TC"', 'type="TCF"').replace(' status="Final"', "")
    _session(monkeypatch, live_act, live_tc.encode())
    activity, confirmations = flex_readers(p.ns.account_id, SECRETS)
    assert activity().content == live_act
    assert len(confirmations(START, END).rows) == 1


def test_paper_du_allows_margin_capability_while_live_requires_cash(monkeypatch):
    from interactive_brokers_platform.application.v2_pilot_facts import allowed_capabilities
    from tests.test_v2_pilot_registration import Harness

    assert allowed_capabilities("DU1234567") == frozenset({"CASH", "MARGIN"})
    assert allowed_capabilities("U1234567") == frozenset({"CASH"})
    # Live U* account still strictly rejects MARGIN capability.
    live_p = _harness(monkeypatch)
    approve(live_p)
    live_margin = replace(
        _report(live_p),
        content=_report(live_p).content.replace(b'accountCapabilities="CASH"', b'accountCapabilities="Margin"'),
    )
    live_p.runtime = replace(live_p.runtime, read_flex=lambda: live_margin)
    assert register(live_p.runtime).reasons == (REVIEW,) and not live_p.ib.writes
    # Paper DU* account allows MARGIN capability under settled-cash guards.
    paper_p = Harness(monkeypatch, paper=True)
    approve(paper_p)
    orig = paper_p.runtime.read_flex()
    paper_margin = replace(orig, content=orig.content.replace(b'accountCapabilities="CASH"', b'accountCapabilities="Margin"'))
    paper_p.runtime = replace(paper_p.runtime, read_flex=lambda: paper_margin)
    assert register(paper_p.runtime).status == "completed" and not paper_p.ib.writes


def test_provisional_close_inside_final_summary_blocks_continuous_roll(monkeypatch):
    p = _pilot(monkeypatch)
    doc = _report(p)
    tag = b"<EquitySummaryByReportDateInBase "
    _next(p, replace(doc, content=doc.content.replace(tag, tag + b'status="Provisional" ')))
    p.runtime = replace(p.runtime, gateway_connected_since=lambda: START)
    assert p.run().reasons == (REVIEW,)
    assert load(p.ns.baseline_state)[1] == 1 and not p.ib.writes


@pytest.mark.parametrize("stamp,expected", [("095959", "completed"), ("100000", "blocked"), ("110000", "blocked")])
def test_final_activity_missing_manual_execution_since_registration(monkeypatch, stamp, expected):
    p = _harness(monkeypatch)
    p.ib.now = p.ib.now.replace(microsecond=500000)
    approve(p)
    assert register(p.runtime).status == "completed"
    _next(p)
    row = ROW.replace("20261208", "20261207").replace("210000", stamp)
    xml = _xml(row).replace(ACCOUNT, p.ns.account_id).replace("20261208", "20261209").replace("20261207", "20261208")
    _session(monkeypatch, _report(p).content, xml.encode())
    activity, confirmations = flex_readers(p.ns.account_id, SECRETS)
    p.runtime = replace(p.runtime, read_flex=activity, read_trade_confirmations=confirmations)
    assert p.run().status == expected and not p.ib.writes
    assert load(p.ns.baseline_state)[1] == (1 if expected == "blocked" else 3)


@pytest.mark.parametrize("field,value", [
    ("execID", "manual"), ("quantity", "2"), ("price", "49.99"), ("commission", "-0.01"), ("commission", "0"),
])
def test_pre_close_confirmation_must_match_settled_activity(monkeypatch, field, value):
    p = _pilot(monkeypatch)
    assert p.run().status == "completed"
    _broker_book(p, 2)
    assert p.run().status == "completed"
    trades = _trade(p, "fill-0") + _trade(p, "fill-1")
    _next(p, _report(p, trades=trades, shares=2, cash="900"))
    fields = dict(execID="fill-1", quantity="1", price="50", commission="0")
    fields[field] = value
    attrs = " ".join(f'{k}="{v}"' for k, v in fields.items())
    row = f'''<TradeConfirm accountId="{ACCOUNT}" levelOfDetail="EXECUTION" {attrs}
        symbol="QLD" assetCategory="STK" currency="USD" buySell="BUY"
        commissionCurrency="USD" tradeDate="20261207" dateTime="20261207;100000"/>'''
    xml = _xml(row).replace(ACCOUNT, p.ns.account_id).replace("20261208", "20261209").replace("20261207", "20261208")
    _session(monkeypatch, xml.encode())
    p.runtime = replace(p.runtime, read_trade_confirmations=flex_readers(p.ns.account_id, SECRETS)[1])
    before = load(p.ns.baseline_state), p.risk.read_state()
    outcome = p.run()
    if value == "0":
        assert outcome.status == "completed" and not p.risk.read_state().fills
    else:
        assert outcome.reasons == (REVIEW,)
        assert before == (load(p.ns.baseline_state), p.risk.read_state())
    assert len(p.ib.writes) == 1


def test_date_range_overlap_before_close_is_not_an_overnight_fill(monkeypatch):
    p = _harness(monkeypatch)
    approve(p)
    earlier = ROW.replace("20261207;210000", "20261207;100000").replace("20261208", "20261207")
    _session(monkeypatch, _xml(earlier).replace(ACCOUNT, p.ns.account_id).encode())
    p.runtime = replace(p.runtime, read_trade_confirmations=flex_readers(p.ns.account_id, SECRETS)[1])
    assert register(p.runtime).status == "completed"


def test_partial_gateway_history_after_booking_boundary_requests_the_next_date(monkeypatch):
    client = _session(monkeypatch, _xml(ROW).encode())
    gap = flex_readers(ACCOUNT, SECRETS)[1](START, START.replace(hour=22))
    assert client.calls[0][1]["td"] == "20261208" and gap.rows[0].execution_id == "synthetic"


def test_naive_or_reversed_gap_never_requests_a_statement(monkeypatch):
    client = _session(monkeypatch)
    read = flex_readers(ACCOUNT, SECRETS)[1]
    for start, end in ((END, START), (START, START), (START.replace(tzinfo=None), END)):
        with pytest.raises(ValueError, match=REVIEW):
            read(start, end)
    assert client.calls == []
