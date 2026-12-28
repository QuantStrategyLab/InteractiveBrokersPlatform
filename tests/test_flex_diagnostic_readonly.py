"""Bounded synthetic Flex reads never acquire publication authority."""
import json

import pytest

from interactive_brokers_platform.application import ibkr_flex_source as source
from tests.test_ibkr_flex_source import PENDING, REFERENCE, SEND, TOKEN, XML, Session


@pytest.fixture(autouse=True)
def no_real_session(monkeypatch):
    def forbidden():
        pytest.fail("synthetic tests must not open a real HTTP session")
    monkeypatch.setattr(source.requests, "Session", forbidden)


def test_pending_diagnostic_collects_original_handle_without_second_generation(monkeypatch):
    session = Session(SEND, PENDING, PENDING, XML)
    delays = []
    monkeypatch.setattr(source.time, "sleep", delays.append)
    out = source.diagnose_activity_flex_ledger(token=TOKEN, query_id="12345",
        expected_account_ids=("DU0000000",), session=session, collect_pending=True)
    assert out["status"] == "available"
    assert delays == [3, 3]
    assert [name for name, _ in session.calls] == ["SendRequest", "GetStatement", "GetStatement", "GetStatement"]
    assert all(params["q"] == REFERENCE for _, params in session.calls[1:])
    assert TOKEN not in json.dumps(out) and REFERENCE not in json.dumps(out)


def test_pending_diagnostic_exhausts_five_collections_without_replacement(monkeypatch):
    session = Session(SEND, *([PENDING] * 6))
    delays = []
    monkeypatch.setattr(source.time, "sleep", delays.append)
    with pytest.raises(source.FlexReportPending) as caught:
        source.diagnose_activity_flex_ledger(token=TOKEN, query_id="12345",
            expected_account_ids=("DU0000000",), session=session, collect_pending=True)
    assert len(session.calls) == 7 and delays == [3] * 5
    assert caught.value.request.reference_code == REFERENCE
    assert sum(name == "SendRequest" for name, _ in session.calls) == 1


@pytest.mark.parametrize("bad", [b"broken XML", b'<FlexStatementResponse><ErrorCode>1012</ErrorCode></FlexStatementResponse>',
    XML.replace(b"DU0000000", b"DU0000001")])
def test_nonpending_parse_or_scope_failures_stop_immediately(monkeypatch, bad):
    session = Session(SEND, PENDING, bad)
    delays = []
    monkeypatch.setattr(source.time, "sleep", delays.append)
    with pytest.raises(source.FlexSourceError):
        source.diagnose_activity_flex_ledger(token=TOKEN, query_id="12345",
            expected_account_ids=("DU0000000",), session=session, collect_pending=True)
    assert len(session.calls) == 3 and delays == [3]


def test_default_diagnostic_keeps_single_collection(monkeypatch):
    session = Session(SEND, PENDING)
    monkeypatch.setattr(source.time, "sleep", lambda _: pytest.fail("default must not wait"))
    with pytest.raises(source.FlexReportPending):
        source.diagnose_activity_flex_ledger(token=TOKEN, query_id="12345",
            expected_account_ids=("DU0000000",), session=session)
    assert len(session.calls) == 2


def test_explicit_approved_report_scope_selects_one_target_without_widening(monkeypatch):
    other = b'<FlexStatement accountId="DU0000001"><AccountInformation currency="USD"/></FlexStatement>'
    report = XML.replace(b"</FlexStatements>", other + b"</FlexStatements>")
    for allowed, succeeds in [(None, False), (("DU0000000", "DU0000001"), True)]:
        session = Session(SEND, report)
        if succeeds:
            out = source.diagnose_activity_flex_ledger(token=TOKEN, query_id="12345",
                expected_account_ids=("DU0000000",), allowed_report_account_ids=allowed, session=session)
            assert out["period"] == {"from": "2026-01-01", "to": "2026-01-31"}
        else:
            with pytest.raises(source.FlexSourceError):
                source.diagnose_activity_flex_ledger(token=TOKEN, query_id="12345",
                    expected_account_ids=("DU0000000",), session=session)
        assert len(session.calls) == 2


@pytest.mark.parametrize("expected,allowed", [((), None), (("DU0000000", "DU0000001"), None),
    (("OTHER",), None), (("DU0000000",), ("DU0000001",)),
    (("DU0000000",), ("DU0000000", "DU0000000"))])
def test_bad_scope_rejected_before_generation(expected, allowed):
    session = Session()
    with pytest.raises(source.FlexSourceError):
        source.diagnose_activity_flex_ledger(token=TOKEN, query_id="12345",
            expected_account_ids=expected, allowed_report_account_ids=allowed, session=session)
    assert session.calls == []
