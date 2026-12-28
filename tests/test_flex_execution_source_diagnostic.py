"""Offline synthetic evidence; never contact IBKR or publish records."""
import json
from xml.etree import ElementTree as ET

import pytest

from interactive_brokers_platform.application import ibkr_flex_source as source
from interactive_brokers_platform.application.ibkr_flex_executions import diagnose_flex_execution_source


PERIOD = {"from": "2026-10-01", "to": "2026-10-27"}
ACCOUNT = "DU0000000"
TOKEN = "synthetic-private-token"
REFERENCE = "987654321098765"
SEND = f"<FlexStatementResponse><Status>Success</Status><ReferenceCode>{REFERENCE}</ReferenceCode></FlexStatementResponse>".encode()
PENDING = b"<FlexStatementResponse><ErrorCode>1019</ErrorCode></FlexStatementResponse>"


def trade(**changes):
    attrs = dict(accountId=ACCOUNT, levelOfDetail="EXECUTION", ibExecID="synthetic.execution.01",
                 tradeID="private-trade-id", tradeDate="20261023", dateTime="20261023;15:46:44",
                 buySell="SELL", quantity="-1", tradePrice="66.325", currency="USD", assetCategory="STK",
                 symbol="PRIVATE", ibCommission="-0.351826545", taxes="0", ibCommissionCurrency="USD",
                 notes="", origTradeID="0", origExecID="0", origTradeDate="0000-00-00", origTradePrice="0", origOrderID="0")
    attrs.update(changes)
    return ET.Element("Trade", {key: value for key, value in attrs.items() if value is not None})


def statement(*rows):
    stmt = ET.Element("FlexStatement", accountId=ACCOUNT, fromDate="20261001", toDate="20261027")
    ET.SubElement(stmt, "AccountInformation", currency="USD")
    ET.SubElement(stmt, "Trades").extend(rows)
    return stmt


def report(*rows):
    root = ET.Element("FlexQueryResponse", type="AF")
    ET.SubElement(root, "FlexStatements").append(statement(*rows))
    return ET.tostring(root)


def diagnostic(*rows):
    return diagnose_flex_execution_source(statement(*rows), source_ref="a" * 64, period=PERIOD)


class Response:
    status_code = 200

    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def iter_content(self, **_):
        yield self.body


class Session:
    def __init__(self, *bodies):
        self.bodies = iter(bodies)
        self.calls = []

    def get(self, url, **kwargs):
        assert kwargs["allow_redirects"] is False
        self.calls.append((url.rsplit("/", 1)[-1], kwargs["params"]))
        return Response(next(self.bodies))


@pytest.fixture(autouse=True)
def no_real_session(monkeypatch):
    monkeypatch.setattr(source.requests, "Session", lambda: pytest.fail("unexpected network session"))


def test_distinct_ids_and_fee_difference_remain_evidence_not_deduplication():
    result = diagnostic(trade(), trade(ibExecID="synthetic.execution.02", ibCommission="-0.001569295"))
    assert result["counts"]["suffix_family_candidate_groups"] == 1
    assert result["counts"]["explicit_correction_signal_rows"] == 0
    assert result["counts"]["repeated_identity_groups"] == 0
    group = result["economic_similarity_groups"][0]
    assert group["distinct_native_id_count"] == 2 and group["fee_comparison"] == "different"
    assert group["suffix_family_candidate_groups"] == 1
    assert group["explicit_correction_signal_rows"] == 0
    assert result["correction_resolution"] == "not_applied"
    assert result["publication_authority_granted"] is False
    assert result["coverage"] == "not_evaluated"
    output = json.dumps(result)
    for private in (ACCOUNT, "synthetic.execution", "private-trade-id", "PRIVATE", "66.325", "0.351826545", "0.001569295"):
        assert private not in output


def test_same_economics_different_families_are_not_corrections():
    result = diagnostic(trade(), trade(ibExecID="unrelated.other.01"))
    assert result["counts"]["suffix_family_candidate_groups"] == 0
    assert result["economic_similarity_groups"][0]["distinct_native_id_count"] == 2
    assert result["economic_similarity_groups"][0]["fee_comparison"] == "same"


def test_exact_repeat_conflict_and_explicit_signals_are_independent():
    result = diagnostic(trade(), trade(), trade(ibCommission="-0.1", notes="CO;PRIVATE-NOTE", origExecID="private-origin-id"))
    assert result["counts"]["repeated_identity_groups"] == 1
    assert result["counts"]["identity_conflict_groups"] == 1
    assert result["counts"]["explicit_correction_signal_rows"] == 1
    assert result["counts"]["notes_correction_signal_rows"] == 1
    assert result["counts"]["original_reference_signal_rows"] == 1
    assert "PRIVATE-NOTE" not in json.dumps(result)
    assert "private-origin-id" not in json.dumps(result)


def test_missing_native_fields_stay_unknown():
    result = diagnostic(trade(notes=None, origExecID=None, ibCommission=None), trade(ibExecID=None))
    assert result["counts"]["notes_unknown_rows"] == 1
    assert result["counts"]["original_fields_unknown_rows"] == 1
    assert result["counts"]["missing_identity_rows"] == 1
    assert result["field_counts"]["origExecID"]["present"] == 1
    assert result["economic_similarity_groups"][0]["fee_comparison"] == "unknown"


def test_comparison_domains_are_random_per_report(monkeypatch):
    from interactive_brokers_platform.application import ibkr_flex_executions as executions
    monkeypatch.setattr(executions.secrets, "token_bytes", lambda size: b"a" * size)
    first = diagnostic(trade(), trade())
    assert first == diagnostic(trade(), trade())
    monkeypatch.setattr(executions.secrets, "token_bytes", lambda size: b"b" * size)
    second = diagnostic(trade(), trade())
    assert first["economic_similarity_groups"][0]["comparison_sha256"] != second["economic_similarity_groups"][0]["comparison_sha256"]
    assert "nonce" not in json.dumps(second)


def test_source_requests_exact_window_and_collects_same_handle(monkeypatch):
    delays = []
    monkeypatch.setattr(source.time, "sleep", delays.append)
    session = Session(SEND, PENDING, report(trade()))
    result = source.diagnose_activity_flex_ledger(token=TOKEN, query_id="12345", expected_account_ids=(ACCOUNT,),
        session=session, collect_pending=True, execution_source_only=True, report_period=PERIOD)
    assert result["period"] == PERIOD
    assert session.calls[0] == ("SendRequest", {"t": TOKEN, "q": "12345", "v": "3", "fd": "20261001", "td": "20261027"})
    assert session.calls[1:] == [("GetStatement", {"t": TOKEN, "q": REFERENCE, "v": "3"})] * 2
    assert delays == [1, 3]


def test_pending_is_bounded_and_never_generates_replacement(monkeypatch):
    delays = []
    monkeypatch.setattr(source.time, "sleep", delays.append)
    session = Session(SEND, *([PENDING] * 6))
    with pytest.raises(source.FlexReportPending):
        source.diagnose_activity_flex_ledger(token=TOKEN, query_id="12345", expected_account_ids=(ACCOUNT,),
            session=session, collect_pending=True, execution_source_only=True, report_period=PERIOD)
    assert len(session.calls) == 7
    assert [name for name, _ in session.calls].count("SendRequest") == 1
    assert delays == [1, 3, 3, 3, 3, 3]


@pytest.mark.parametrize("code", ["1012", "1013", "1014", "1015", "1017", "1018", "1021"])
def test_permanent_provider_failures_stop_without_retry(monkeypatch, code):
    monkeypatch.setattr(source.time, "sleep", lambda _: None)
    session = Session(SEND, f"<FlexStatementResponse><ErrorCode>{code}</ErrorCode></FlexStatementResponse>".encode())
    with pytest.raises(source.FlexSourceError):
        source.diagnose_activity_flex_ledger(token=TOKEN, query_id="12345", expected_account_ids=(ACCOUNT,),
            session=session, collect_pending=True, execution_source_only=True, report_period=PERIOD)
    assert len(session.calls) == 2


@pytest.mark.parametrize("mutation", ["account", "unknown_account", "period", "date", "type"])
def test_scope_period_and_native_date_checks_remain_fail_closed(monkeypatch, mutation):
    monkeypatch.setattr(source.time, "sleep", lambda _: None)
    root = ET.fromstring(report(trade()))
    stmt = root.find("./FlexStatements/FlexStatement")
    if mutation == "account":
        stmt.find("./Trades/Trade").set("accountId", "DU9999999")
    elif mutation == "unknown_account":
        ET.SubElement(root.find("FlexStatements"), "FlexStatement", accountId="DU9999999")
    elif mutation == "period":
        stmt.set("toDate", "20261026")
    elif mutation == "date":
        stmt.find("./Trades/Trade").set("tradeDate", "20260930")
    else:
        root.set("type", "CONFIRM")
    session = Session(SEND, ET.tostring(root))
    with pytest.raises(ValueError):
        source.diagnose_activity_flex_ledger(token=TOKEN, query_id="12345", expected_account_ids=(ACCOUNT,),
            session=session, collect_pending=True, execution_source_only=True, report_period=PERIOD)
    assert len(session.calls) == 2


def test_fee_comparison_preserves_all_native_decimal_digits():
    result = diagnostic(trade(ibCommission="-123456789012.123456789012345678"),
                        trade(ibExecID="another.id", ibCommission="-123456789012.123456789012345679"))
    assert result["economic_similarity_groups"][0]["fee_comparison"] == "different"
