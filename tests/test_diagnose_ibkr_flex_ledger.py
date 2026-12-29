import json
import hashlib

import pytest

from interactive_brokers_platform.application.ibkr_flex_source import FlexReport


def _cash_report():
    xml = ('<FlexQueryResponse type="AF"><FlexStatements count="1">'
        '<FlexStatement accountId="DU0000000" fromDate="20260101" toDate="20260131">'
        '<CashReport><CashReportCurrency currency="USD" endingSettledCash="678.123456" '
        'privateKey="PRIVATE_CANARY"/></CashReport></FlexStatement></FlexStatements></FlexQueryResponse>').encode()
    return FlexReport(content=xml, content_sha256=hashlib.sha256(xml).hexdigest())


def test_cash_diagnostic_accepts_verified_period_end_without_current_cash_authority():
    from interactive_brokers_platform.application.ibkr_flex_ledger import build_flex_cash_diagnostic, build_flex_ledger
    report = _cash_report()
    content = report.content.replace(b'currency="USD" endingSettledCash=',
        b'accountId="DU0000000" model="" fromDate="20260101" toDate="20260131" currency="USD" endingCash="0" endingSettledCash=')
    report = FlexReport(content=content, content_sha256=hashlib.sha256(content).hexdigest())
    result = build_flex_cash_diagnostic(build_flex_ledger(report, expected_account_ids=("DU0000000",)))
    assert result["period_cash"] == {"status": "available_period_end", "missing": []}
    assert result["cash_report"]["spendable_cash_verified"] is False


@pytest.mark.parametrize("raw,expected", [("Cash", "CASH"), ("Margin", "MARGIN"),
    ("Portfolio Margin", "PORTFOLIO_MARGIN"), ("", "MISSING"), (None, "MISSING"),
    ("PRIVATE_CAPABILITY_CANARY", "UNRECOGNIZED")])
def test_cash_reports_only_statement_account_capability_enum(raw, expected):
    report = _cash_report()
    attribute = f' accountCapabilities="{raw}"' if raw is not None else ''
    info = f'<AccountInformation accountId="DU0000000" accountType="Margin" currency="USD"{attribute}/>'
    content = report.content.replace(b'<CashReport>', info.encode() + b'<CashReport>')
    report = FlexReport(content=content, content_sha256=hashlib.sha256(content).hexdigest())
    from interactive_brokers_platform.application.ibkr_flex_ledger import build_flex_cash_diagnostic, build_flex_ledger
    value = build_flex_cash_diagnostic(build_flex_ledger(report, expected_account_ids=("DU0000000",)))
    output = json.dumps(value)
    assert value["account_capabilities"] == expected
    assert value["scope"] == "STATEMENT_PERIOD_END_ONLY"
    assert value["cash_report"]["spendable_cash_verified"] is False
    assert all(text not in output for text in ("PRIVATE_CAPABILITY_CANARY", "DU0000000", "678.123456", "synthetic-token"))


@pytest.mark.parametrize("foreign", [False, True])
def test_account_capability_never_selects_first_duplicate_or_foreign_row(foreign):
    from interactive_brokers_platform.application.ibkr_flex_ledger import build_flex_cash_diagnostic, build_flex_ledger
    from interactive_brokers_platform.application.ibkr_flex_source import FlexSourceError
    report = _cash_report()
    info = b'<AccountInformation accountId="DU0000000" currency="USD" accountCapabilities="Cash"/>'
    info += b'<AccountInformation accountId="DU0000001" currency="USD" accountCapabilities="Margin"/>' if foreign else info
    content = report.content.replace(b'<CashReport>', info + b'<CashReport>')
    report = FlexReport(content=content, content_sha256=hashlib.sha256(content).hexdigest())
    if foreign:
        with pytest.raises(FlexSourceError):
            build_flex_ledger(report, expected_account_ids=("DU0000000",))
    else:
        result = build_flex_cash_diagnostic(build_flex_ledger(report, expected_account_ids=("DU0000000",)))
        assert result["account_capabilities"] == "AMBIGUOUS"
