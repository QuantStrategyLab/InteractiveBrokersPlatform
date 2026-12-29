"""Configured coverage observes one synthetic report, never values or authority."""
import json

import pytest

from interactive_brokers_platform.application import ibkr_flex_source as source
from tests.test_ibkr_flex_source import PENDING, REFERENCE, SEND, TOKEN, XML, Session

EXTRA = b'''<FlexStatement accountId="DU0000002" fromDate="20260101" toDate="20260131">
<AccountInformation currency="USD"/><ChangeInNAV twr="7654.9876"/>
<Trades><Trade accountId="DU0000002" amount="7654.9876" privateKey="PRIVATE_CANARY"/></Trades>
<CashTransactions/><OpenPositions><Unexpected privateKey="PRIVATE_CANARY"/></OpenPositions>
</FlexStatement>'''
REPORT = XML.replace(b'</FlexStatements>', EXTRA + b'</FlexStatements>')


@pytest.fixture(autouse=True)
def no_real_transport(monkeypatch):
    monkeypatch.setattr(source.requests, 'Session', lambda: pytest.fail('no real HTTP'))


def run(*bodies):
    session = Session(SEND, *(bodies or (REPORT,)))
    accounts = {slot: f"DU000000{i}" for i, slot in enumerate(source.CONFIGURED_COVERAGE_SLOTS)}
    try:
        result = source.diagnose_configured_flex_coverage(
            token=TOKEN, query_id="12345", expected_account_ids=("DU0000000",),
            configured_account_ids=accounts, session=session)
    except source.FlexReportPending as exc:
        return type(exc), {}, str(exc), session
    except source.FlexSourceError as exc:
        return type(exc), exc.safe_diagnostic, json.dumps(exc.safe_diagnostic), session
    return None, result, json.dumps(result), session


def test_one_report_four_fixed_slots_and_missing_vs_empty():
    status, out, text, session = run()
    assert status is None and out['coverage'] == 'not_evaluated'
    assert [name for name, _ in session.calls] == ['SendRequest', 'GetStatement']
    assert set(out['accounts']) == set(source.CONFIGURED_COVERAGE_SLOTS)
    missing = out['accounts']['additional-1']
    assert missing['statement_present'] is False and missing['native_twr_field_present'] is None
    assert missing['period'] == {'from': None, 'to': None}
    assert all(row['record_count'] is None for row in missing['sections'].values())
    observed = out['accounts']['additional-2']
    assert observed['statement_present'] is True and observed['native_twr_field_present'] is True
    assert observed['period'] == {'from': '2026-01-01', 'to': '2026-01-31'}
    assert observed['sections']['Trades']['record_count'] == 1
    assert observed['sections']['CashTransactions'] == {
        'section_count': 1, 'record_count': 0, 'unsupported_record_count': 0}
    assert observed['sections']['CashReport']['record_count'] is None
    assert observed['sections']['OpenPositions']['unsupported_record_count'] == 1
    for private in (TOKEN, REFERENCE, 'DU000000', '7654.9876', 'PRIVATE_CANARY', 'privateKey', 'gs://'):
        assert private not in text


def test_missing_twr_field_and_invalid_date_never_become_return_or_invented_date():
    report = REPORT.replace(b'twr="7654.9876"', b'').replace(b'fromDate="20260101"', b'fromDate="PRIVATE_CANARY"')
    status, out, text, _ = run(report)
    assert status is None
    assert out['accounts']['additional-2']['native_twr_field_present'] is False
    assert out['accounts']['additional-2']['period']['from'] is None
    assert 'PRIVATE_CANARY' not in text


@pytest.mark.parametrize(('section', 'expected'), [
    (b'', {'section_count': 0, 'record_count': None, 'unsupported_record_count': 0}),
    (b'<CorporateActions/>', {'section_count': 1, 'record_count': 0, 'unsupported_record_count': 0}),
    (b'''<CorporateActions accountId="DU0000002">
      <CorporateAction accountId="DU0000002" symbol="PRIVATE_ASSET" amount="7654.9876"/>
      <CorporateAction description="PRIVATE_CANARY"/>
      <Unknown privateKey="PRIVATE_CANARY"/>
    </CorporateActions>''', {'section_count': 1, 'record_count': 2, 'unsupported_record_count': 1}),
])
def test_corporate_actions_native_counts_keep_absent_empty_and_private_values_distinct(
    section, expected,
):
    report = REPORT.replace(b'<CashTransactions/>', section + b'<CashTransactions/>')
    status, out, text, session = run(report)
    assert status is None
    assert out['accounts']['additional-2']['sections']['CorporateActions'] == expected
    assert out['accounts']['primary']['sections']['CorporateActions']['record_count'] is None
    assert out['accounts']['additional-1']['sections']['CorporateActions']['record_count'] is None
    assert [name for name, _ in session.calls] == ['SendRequest', 'GetStatement']
    for private in (TOKEN, REFERENCE, 'DU000000', 'PRIVATE_ASSET', '7654.9876', 'PRIVATE_CANARY', 'privateKey'):
        assert private not in text


@pytest.mark.parametrize('tag', ['CorporateActions', 'CorporateAction'])
def test_corporate_actions_container_and_row_cannot_cross_account_scope(tag):
    container_account = ' accountId="DU0000003"' if tag == 'CorporateActions' else ''
    row_account = ' accountId="DU0000003"' if tag == 'CorporateAction' else ''
    section = f'<CorporateActions{container_account}><CorporateAction{row_account}/></CorporateActions>'.encode()
    report = REPORT.replace(b'<CashTransactions/>', section + b'<CashTransactions/>')
    status, out, text, session = run(report)
    assert status is source.FlexSourceError
    assert out['source_failure_kind'] == 'scope'
    assert out['nested_account_mismatch'] is True
    assert [name for name, _ in session.calls] == ['SendRequest', 'GetStatement']
    assert 'DU000000' not in text


def test_scope_failure_preserves_only_independently_verified_cash_sections():
    cash = (
        b'<CashReport><CashReportCurrency accountId="DU0000002" model="" currency="USD" '
        b'fromDate="20260101" toDate="20260131" endingCash="7654.9876" endingSettledCash="0"/></CashReport>'
    )
    report = REPORT.replace(
        b'<CashTransactions/>', b'<CashTransactions><CashTransaction accountId="DU0000003"/></CashTransactions>' + cash
    )
    status, result, text, session = run(report)
    assert status is source.FlexSourceError and result['nested_account_mismatch']
    accounts = result['cash_report_accounts']
    assert accounts['additional-2'] == {
        'statement_present': True,
        'period': {'from': '2026-01-01', 'to': '2026-01-31'},
        'period_cash': {'status': 'available_period_end', 'missing': []},
    }
    assert accounts['additional-1']['period_cash']['missing'] == ['statement_missing']
    assert [name for name, _ in session.calls] == ['SendRequest', 'GetStatement']
    assert '7654.9876' not in text and 'DU000000' not in text

    wrong_account = cash.replace(b'DU0000002', b'DU0000003')
    _, result, _, _ = run(report.replace(cash, wrong_account))
    assert result['cash_report_accounts']['additional-2']['period_cash'] == {
        'status': 'incomplete', 'missing': ['cash_row_account_unverified'],
    }


@pytest.mark.parametrize('change', ['unknown', 'duplicate', 'primary_absent', 'row_mismatch', 'wrong_type'])
def test_report_scope_and_type_never_relaxed(change):
    report = REPORT
    if change == 'unknown': report = report.replace(b'DU0000002', b'DU0000009')
    elif change == 'duplicate': report = report.replace(b'</FlexStatements>', EXTRA + b'</FlexStatements>')
    elif change == 'primary_absent': report = report.replace(b'DU0000000', b'DU0000001')
    elif change == 'row_mismatch': report = report.replace(b'<Trade accountId="DU0000002"', b'<Trade accountId="DU0000003"')
    else: report = report.replace(b'type="AF"', b'type="TC"')
    status, out, text, session = run(report)
    assert status is source.FlexSourceError
    assert [name for name, _ in session.calls] == ['SendRequest', 'GetStatement']
    assert 'DU000000' not in text and 'PRIVATE_CANARY' not in text
    if change in {'unknown', 'duplicate', 'primary_absent', 'wrong_type'}:
        assert 'cash_report_accounts' not in out


def test_pending_only_collects_original_request(monkeypatch):
    delays = []
    monkeypatch.setattr(source.time, 'sleep', delays.append)
    status, _, _, session = run(PENDING, PENDING, REPORT)
    assert status is None and delays == [3, 3]
    assert [name for name, _ in session.calls] == ['SendRequest', 'GetStatement', 'GetStatement', 'GetStatement']
    assert all(params['q'] == REFERENCE for _, params in session.calls[1:])


def test_pending_exhaustion_does_not_regenerate(monkeypatch):
    monkeypatch.setattr(source.time, 'sleep', lambda _: None)
    status, out, text, session = run(*([PENDING] * 6))
    assert status is source.FlexReportPending
    assert len(session.calls) == 7
    assert sum(name == 'SendRequest' for name, _ in session.calls) == 1
    assert REFERENCE not in text


def test_provider_failure_is_not_retried():
    error = b'<FlexStatementResponse><ErrorCode>1012</ErrorCode></FlexStatementResponse>'
    status, out, _, session = run(error)
    assert status is source.FlexSourceError and len(session.calls) == 2


def test_recovery_source_fields_are_classified_without_claiming_comparison():
    position = b'''<OpenPositions><OpenPosition accountId="DU0000002" model="" symbol="PRIVATE_ASSET" currency="USD" conid="42" assetCategory="STK" reportDate="20260131" levelOfDetail="SUMMARY" position="7654.9876" costBasisPrice="7654.9876"/></OpenPositions>'''
    cash = b'''<CashReport><CashReportCurrency accountId="DU0000002" model="" currency="USD" fromDate="20260101" toDate="20260131" reportDate="20260131" endingCash="7654.9876" endingSettledCash="7654.9876"/></CashReport>'''
    report = REPORT.replace(b'<OpenPositions><Unexpected privateKey="PRIVATE_CANARY"/></OpenPositions>', position + cash)
    status, result, text, session = run(report)
    assert status is None
    comparison = result['accounts']['additional-2']['recovery_comparability']
    assert comparison['positions']['source_fields_valid'] is True
    assert comparison['cash']['source_fields_valid'] is True
    assert 'position_time_alignment_unverified' in comparison['positions']['reasons']
    assert 'position_scope_unverified' in comparison['positions']['reasons']
    assert 'cash_balance_semantics_unverified' in comparison['cash']['reasons']
    assert 'cash_time_alignment_unverified' in comparison['cash']['reasons']
    assert [name for name, _ in session.calls] == ['SendRequest', 'GetStatement']
    for private in ('DU0000002', 'PRIVATE_ASSET', '7654.9876'):
        assert private not in text


def test_recovery_rejects_lot_and_wrong_date_and_ignores_unknown_details():
    position = b'''<OpenPositions><OpenPosition accountId="DU0000002" model="" symbol="PRIVATE_ASSET" currency="USD" conid="42" assetCategory="STK" reportDate="20260130" levelOfDetail="LOT" position="1" costBasisPrice="1"/><Unknown/></OpenPositions>'''
    report = REPORT.replace(b'<OpenPositions><Unexpected privateKey="PRIVATE_CANARY"/></OpenPositions>', position)
    _, result, text, _ = run(report)
    item = result['accounts']['additional-2']['recovery_comparability']['positions']
    assert item['source_fields_valid'] is False
    assert {'position_detail_not_summary', 'position_report_date_mismatch', 'positions_unsupported_rows'} <= set(item['reasons'])
    assert 'PRIVATE_ASSET' not in text


@pytest.mark.parametrize('number', ['1_0', 'NaN', '9' * 257, ' 1 ', '1e9999'])
def test_recovery_numeric_shape_rejects_unsupported_input(number):
    assert source._finite_decimal(number) is False
