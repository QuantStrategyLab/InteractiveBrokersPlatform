"""Cash-flow source diagnostics observe fields, never publish or expose values."""
import json

import pytest

from interactive_brokers_platform.application import ibkr_flex_source as source
from tests.test_ibkr_flex_source import SEND, PENDING, TOKEN, Session

XML = b'''<FlexQueryResponse type="AF"><FlexStatements><FlexStatement accountId="DU0000000" fromDate="20260101" toDate="20260131" period="PRIVATE_PERIOD">
<AccountInformation currency="USD"/>
<CashTransactions><CashTransaction accountId="DU0000000" currency="USD" amount="3456.123456" type="Deposits &amp; Withdrawals" dateTime="20260105;110000" transactionID="PRIVATE_TRANSACTION" timeZone="UTC" privateKey="PRIVATE_CANARY"/></CashTransactions>
<StmtFunds><StatementOfFundsLine accountId="DU0000000" currency="USD" amount="3456.123456" activityCode="DEP" date="20260105" transactionID="PRIVATE_TRANSACTION"/></StmtFunds>
</FlexStatement></FlexStatements></FlexQueryResponse>'''


def read(xml=XML):
    session = Session(SEND, xml)
    result = source.diagnose_activity_flex_ledger(token=TOKEN, query_id="12345",
        expected_account_ids=("DU0000000",), session=session, cashflow_source_only=True)
    return result, json.dumps(result), session


def test_cashflow_source_uses_one_read_and_reports_only_field_shapes():
    out, text, session = read()
    assert [x[0] for x in session.calls] == ['SendRequest', 'GetStatement']
    assert out['schema_version'] == 'ibkr_flex_cashflow_diagnostic.v1'
    assert out['status'] == 'observed_source_shape'
    shape = out['cashflow_source_diagnostic']
    assert shape['coverage'] == 'not_evaluated'
    cash = shape['sections']['CashTransactions']
    assert cash['record_count'] == 1
    assert cash['date_time_format_counts']['dateTime'] == {'local_datetime': 1}
    assert cash['timezone_format_counts']['timeZone'] == {'utc_label': 1}
    assert shape['sections']['StmtFunds']['date_time_format_counts']['date'] == {'date_only': 1}
    for private in ('3456.123456', 'DU0000000', TOKEN, 'PRIVATE_CANARY', 'PRIVATE_TRANSACTION', 'PRIVATE_PERIOD', 'privateKey'):
        assert private not in text


@pytest.mark.parametrize('section', [b'', b'<CashTransactions/>', b'<CashTransactions><Unexpected privateKey="PRIVATE_CANARY"/></CashTransactions>'])
def test_missing_empty_and_unsupported_sections_remain_distinct(section):
    xml = XML[:XML.index(b'<CashTransactions>')] + section + XML[XML.index(b'<StmtFunds>'):]
    out, text, _ = read(xml)
    cash = out['cashflow_source_diagnostic']['sections']['CashTransactions']
    assert cash['record_count'] == 0 and cash['field_type_counts'] == {}
    assert cash['section_count'] == (0 if not section else 1)
    assert cash['unsupported_record_count'] == (1 if b'Unexpected' in section else 0)
    assert 'PRIVATE_CANARY' not in text
    assert out['cashflow_source_diagnostic']['coverage'] == 'not_evaluated'


def test_source_rejects_conflicting_modes_without_network():
    session = Session()
    with pytest.raises(source.FlexSourceError):
        source.diagnose_activity_flex_ledger(token=TOKEN, query_id='12345', expected_account_ids=('DU0000000',),
            session=session, cash_report_only=True, cashflow_source_only=True)
    assert session.calls == []


def test_unparseable_amount_is_a_safe_format_count_not_a_value():
    out, text, _ = read(XML.replace(b'amount="3456.123456"', b'amount="PRIVATE_CANARY"'))
    assert out['cashflow_source_diagnostic']['sections']['CashTransactions']['field_type_counts']['amount'] == {'unsupported_text': 1}
    assert 'PRIVATE_CANARY' not in text


def test_cashflow_pending_collects_original_handle_without_publishing(monkeypatch):
    session = Session(SEND, PENDING, XML)
    delays = []
    monkeypatch.setattr(source.time, 'sleep', delays.append)
    out = source.diagnose_activity_flex_ledger(token=TOKEN, query_id='12345', expected_account_ids=('DU0000000',),
        session=session, collect_pending=True, cashflow_source_only=True)
    assert out['status'] == 'observed_source_shape'
    assert [x[0] for x in session.calls] == ['SendRequest', 'GetStatement', 'GetStatement']
    assert delays == [3]


def test_cashflow_explicit_period_uses_one_generation_with_bounded_dates():
    session = Session(SEND, XML)
    out = source.diagnose_activity_flex_ledger(token=TOKEN, query_id='12345', expected_account_ids=('DU0000000',),
        session=session, cashflow_source_only=True, report_period={'from': '2026-01-01', 'to': '2026-01-31'})
    assert out['period'] == {'from': '2026-01-01', 'to': '2026-01-31'}
    assert [name for name, _ in session.calls] == ['SendRequest', 'GetStatement']
    assert session.calls[0][1]['fd'] == '20260101' and session.calls[0][1]['td'] == '20260131'


@pytest.mark.parametrize('period', [{'from': '2026-01-01'}, {'from': '2026-01-01', 'to': '2026-02-01'},
    {'from': '2026-01-02', 'to': '2026-01-01'}, {'from': 'PRIVATE_CANARY', 'to': '2026-01-31'}])
def test_bad_source_period_never_starts_a_request(period):
    session = Session()
    with pytest.raises(source.FlexSourceError):
        source.diagnose_activity_flex_ledger(token=TOKEN, query_id='12345', expected_account_ids=('DU0000000',),
            session=session, cashflow_source_only=True, report_period=period)
    assert session.calls == []
