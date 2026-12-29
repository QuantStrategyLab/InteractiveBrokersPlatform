"""End-of-day balances from one synthetic Flex statement."""

import io
import json
from urllib.error import HTTPError

import pytest

from interactive_brokers_platform.application.ibkr_flex_account_facts import AccountFactsError, build_flex_account_facts
from interactive_brokers_platform.application.ibkr_flex_ledger import build_flex_ledger
from interactive_brokers_platform.application.ibkr_flex_source import FlexReport
from scripts import publish_flex_account_facts as sender
from scripts import publish_ibkr_flex_period_return as cli
from tests.test_publish_ibkr_flex_period_return import FlexSession, Opener, Response, configure

ACCOUNT = "DU0000000"
CONFIG = dict(target_id="synthetic-target", source_binding_id="a" * 64, account_scope="synthetic-live",
              expected_account_ids=[ACCOUNT])
POSITION = ('<OpenPosition accountId="{a}" model="" assetCategory="{kind}" currency="USD" symbol="{symbol}" position="3" '
            'positionValue="{value}" costBasisPrice="10.5" levelOfDetail="SUMMARY" reportDate="{day}"/>')


def row(symbol="TEST", kind="STK", day="20260130", value="33.30"):
    return POSITION.format(a=ACCOUNT, symbol=symbol, kind=kind, day=day, value=value)


def xml(positions="", *, section=True, cash='endingCash="66.70" endingSettledCash="60"'):
    held = f"<OpenPositions>{positions}</OpenPositions>" if section else ""
    nav = f'<ChangeInNAV accountId="{ACCOUNT}" model="" currency="USD" fromDate="20260130" toDate="20260130" twr="1" endingValue="100.00"/>'
    return (f'<FlexQueryResponse type="AF"><FlexStatements><FlexStatement accountId="{ACCOUNT}" fromDate="20260130" '
            f'toDate="20260130"><AccountInformation currency="USD" model=""/>{nav}<CashReport><CashReportCurrency '
            f'accountId="{ACCOUNT}" model="" currency="USD" fromDate="20260130" toDate="20260130" {cash}/></CashReport>'
            f'{held}</FlexStatement></FlexStatements></FlexQueryResponse>').encode()


def ledger(content):
    return build_flex_ledger(FlexReport(content=content, content_sha256="b" * 64), expected_account_ids=[ACCOUNT])


def test_balances_cash_and_holdings_of_the_statement_day():
    facts = build_flex_account_facts(ledger(xml(row() + row("OPT 1", "OPT") + row("ABC", value=""))), **CONFIG)
    assert facts["observation_date"] == "2026-01-30" and facts["observed_finished_at"] == "2026-01-30T21:00:00+00:00"
    assert facts["broker_reported_balances"] == [{"currency": "USD", "net_assets": "100.00"}]
    assert facts["cash"] == [{"currency": "USD", "cash_balance": "66.70", "source_tag": "CashBalance"}]
    assert facts["broker_reported_positions"] == [
        {"symbol": "ABC", "quantity": "3", "market_value": None, "currency": "USD", "avg_cost": "10.5"},
        {"symbol": "TEST", "quantity": "3", "market_value": "33.3", "currency": "USD", "avg_cost": "10.5"}]
    assert facts["broker_reported_positions_complete"] is True


def test_amounts_keep_at_most_the_eight_decimals_that_the_console_stores():
    content = xml(cash='endingCash="66.123456789" endingSettledCash="60"').replace(b'endingValue="100.00"', b'endingValue="100.000000004"')
    facts = build_flex_account_facts(ledger(content), **CONFIG)
    assert facts["broker_reported_balances"][0]["net_assets"] == "100.00000000"
    assert facts["cash"][0]["cash_balance"] == "66.12345679"


def test_no_holdings_is_an_empty_list_and_unknown_holdings_are_left_out():
    assert build_flex_account_facts(ledger(xml()), **CONFIG)["broker_reported_positions"] == []
    for content in (xml(section=False), xml(row(day="20260129")), xml(row() + row())):
        assert "broker_reported_positions" not in build_flex_account_facts(ledger(content), **CONFIG)


def test_missing_cash_or_other_account_is_refused():
    with pytest.raises(AccountFactsError, match="balances_unavailable"):
        build_flex_account_facts(ledger(xml(cash='endingCash=""')), **CONFIG)
    with pytest.raises(AccountFactsError, match="identity_mismatch"):
        build_flex_account_facts(ledger(xml()), **{**CONFIG, "expected_account_ids": ["DU0000001"]})


class Console(Opener):
    def __init__(self, error=None):
        super().__init__()
        self.facts, self.facts_error = [], error

    def open(self, request, *, timeout):
        if request.full_url != sender.SYNC_URL:
            return super().open(request, timeout=timeout)
        self.facts.append(json.loads(request.data))
        assert request.get_header("Authorization") == "Bearer synthetic-sync-token"
        if self.facts_error:
            code, reason = self.facts_error
            raise HTTPError(request.full_url, code, "refused", {}, io.BytesIO(json.dumps({"error": reason}).encode()))
        return Response(json.dumps({"ok": True, "stored": True, "unchanged": False, "account_key": "synthetic-account-key",
                                    "observation_date": self.facts[-1]["observation_date"]}).encode())


@pytest.mark.parametrize("error,status,code", [
    (None, "published", 0), ((409, "account_facts_stale_write"), "newer_stored", 0),
    ((409, "account_facts_identity_mismatch"), "sync_rejected", 1), ((503, "down"), "sync_unknown", 1)])
def test_the_daily_run_reports_the_balances(monkeypatch, capsys, error, status, code):
    configure(monkeypatch)
    console = Console(error)
    monkeypatch.setattr(cli.requests, "Session", lambda: FlexSession(xml(row())))
    for module in (cli, sender):
        monkeypatch.setattr(module, "build_opener", lambda *_args: console)
    assert cli.main() == code
    output, errors = capsys.readouterr()
    assert ("refused account facts: account_facts_identity_mismatch" in errors) == (status == "sync_rejected")
    assert json.loads(output)["account_facts"] == {"primary": status}
    assert len(console.facts) == 1 and "66.7" not in output and ACCOUNT not in output
