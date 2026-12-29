"""Offline, account-scoped IB observations and the real QPK evidence latch."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from math import isnan
from types import SimpleNamespace as Row

import pytest
from ib_insync import Position, Stock
from ib_insync.wrapper import Wrapper
from quant_platform_kit.common.execution_state import AccountSubmissionSession, ExecutionMarkerStore
from quant_platform_kit.common.pilot_cap_state_store import FilePilotCapStateStore
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard
from quant_platform_kit.risk.pilot_execution_limits import PilotQuote

from interactive_brokers_platform.application.ibkr_flex_source import FlexReport
from interactive_brokers_platform.application.v2_pilot_facts import (
    PilotBaseline, _account_values, _usd_values, collect_pilot_facts,
)
from tests.synthetic_account_refresh import SyntheticAccountRefresh
from tests.test_v2_pilot_config import ACCOUNT, BINDING, CAP, NOW, config

DAY = NOW.date()
PRIOR = PilotBaseline(
    account_id=ACCOUNT, pilot_start=DAY, trade_date=DAY, day_start_nav_usd=D(1000),
    realized_offset_usd=D(0), initial_unrealized_usd=D(0), flex_through=DAY - timedelta(days=1),
    observed_at=NOW - timedelta(seconds=5), cash_usd=D(1000), execution_ids=frozenset(),
    positions={},
)
STOCK = Row(symbol="QLD", currency="USD", secType="STK")
QUOTES = {"QLD": PilotQuote("QLD", D("49.99"), D(50), "USD", "feed", NOW)}
KEYS = {(21, 1, 7): "buy-key", (22, 2, 7): "sell-key"}


def report(funds='<StmtFunds status="Final"/>', end="20261207", capabilities="CASH", events=""):
    attribute = f'accountCapabilities="{capabilities}"' if capabilities else ""
    content = f"""<FlexQueryResponse type="AF"><FlexStatements>
        <FlexStatement status="Final" accountId="{ACCOUNT}" fromDate="20261206" toDate="{end}">
        <AccountInformation status="Final" currency="USD" {attribute}/>
        {funds}{events}</FlexStatement></FlexStatements></FlexQueryResponse>"""
    return FlexReport("a" * 64, content.encode())


class FakeIB(SyntheticAccountRefresh):
    RequestTimeout = 0
    RaiseRequestErrors = False

    def __init__(self):
        self.accounts = [ACCOUNT]
        self.values: dict = {
            tag: Row(account=ACCOUNT, currency="USD", tag=tag, value=value, modelCode="")
            for tag, value in dict(NetLiquidation="1000", RealizedPnL="0", UnrealizedPnL="0",
                                   TotalCashValue="1000", SettledCash="990").items()
        }
        self.positions = []
        self.active = []
        self.cached = []
        self.executions = []
        self.reports = []
        self.refreshes = 0

    def managedAccounts(self):
        return self.accounts

    def reqPositions(self):
        return self.positions

    def accountValues(self):
        self.refreshes += 1
        return list(self.values.values())

    def paper_ledger(self):
        del self.values["SettledCash"], self.values["RealizedPnL"], self.values["UnrealizedPnL"]

        def add(tag, value, currency="USD"):
            self.values[tag, currency] = Row(account=self.accounts[0], currency=currency, tag=tag,
                                             value=value, modelCode="")

        add("SettledCashByDate", "20261208:1000.00420000")
        for currency in ("USD", "BASE"):
            for tag, value in (("CashBalance", "1000"), ("NetLiquidationByCurrency", "1000"),
                               ("RealizedPnL", "0"), ("UnrealizedPnL", "0")):
                add("$LEDGER-" + tag, value, currency)

    def dual_updates(self, tag, first, second):
        self.values[tag].value = first

        def refresh(account):
            wrapper = Wrapper(self)
            for row in self.accountValues():
                wrapper.updateAccountValue(row.tag, row.value, row.currency, row.account)
            wrapper.accountUpdateMulti(1, account, "", tag, second, "USD")

        self.reqAccountUpdates = refresh

    def reqAllOpenOrders(self):
        return self.active

    def openTrades(self):
        return self.cached

    execution_start = "20261208 01:00:00 UTC"

    def reqExecutions(self, request) -> list[Row] | None:
        assert self.RaiseRequestErrors and self.RequestTimeout > 0
        assert request.acctCode == ACCOUNT and request.time == self.execution_start
        return self.executions

    def fills(self):
        return self.reports


def collect(ib, *, baseline=PRIOR, now=NOW, flex_report=None, order_keys=KEYS):
    return collect_pilot_facts(
        ib=ib, config=config(), baseline=baseline, now=now, flex_report=flex_report or report(),
        quotes=QUOTES, order_keys=order_keys,
    )


def fill(eid="exec-a", price=50, side="BOT", fee=0.25):
    ex = Row(acctNumber=ACCOUNT, execId=eid, time=NOW, side=side, shares=1, price=price,
             permId=21 if side == "BOT" else 22, clientId=1 if side == "BOT" else 2, orderId=7)
    return Row(contract=STOCK, execution=ex, commissionReport=Row(execId=eid, currency="USD", commission=fee))


def trade(action):
    buy = action == "BUY"
    order = Row(account=ACCOUNT, action=action, orderType="LMT", tif="DAY", outsideRth=False,
                lmtPrice=48, totalQuantity=3,
                permId=21 if buy else 22, clientId=1 if buy else 2, orderId=7)
    return Row(contract=STOCK, order=order, orderStatus=Row(remaining=2, filled=1))


def test_one_refresh_for_both_views_with_pilot_pnl_offsets():
    ib = FakeIB()
    ib.values["NetLiquidation"].value = "998"
    ib.values["RealizedPnL"].value = "-4"
    ib.values["UnrealizedPnL"].value = "3"
    prior = replace(PRIOR, realized_offset_usd=D(1), initial_unrealized_usd=D(2))
    snapshot = collect(ib, baseline=prior)
    facts = snapshot.risk
    assert ib.refreshes == 1 and not ib.RaiseRequestErrors and ib.RequestTimeout == 0
    assert facts.exposure.observed_at == facts.loss.observed_at == facts.account.observed_at == NOW
    assert facts.loss.nav_usd == facts.exposure.nav_usd == 998
    assert facts.loss.realized_pnl_since_start == facts.account.realized_pnl == -3
    assert facts.loss.unrealized_pnl_since_start == facts.account.unrealized_pnl == 1
    assert snapshot.settled_cash_usd == 990 and snapshot.available_settled_cash_usd == 987


def test_paper_ledger_caps_settlement_in_both_views():
    ib = FakeIB()
    ib.paper_ledger()
    snapshot = collect(ib)
    assert snapshot.settled_cash_usd == snapshot.cash_usd == 1000
    assert snapshot.available_settled_cash_usd == 997
    ib.values["TotalCashValue"].value = "999.99"
    values, stable = _account_values(ib, ACCOUNT, NOW, None, automatic=True)
    assert stable and values["SettledCash"] == D("999.99")
    del ib.values["TotalCashValue"], ib.values["NetLiquidation"]
    values, stable = _account_values(ib, ACCOUNT, NOW, None, automatic=True)
    assert stable and values["SettledCash"] == values["TotalCashValue"] == values["NetLiquidation"] == 1000
    assert values["RealizedPnL"] == values["UnrealizedPnL"] == 0


@pytest.mark.parametrize("plain,expected", [("900", 900), ("990", 950)])
def test_pilot_uses_lower_settlement_across_tags_and_equal_repeats(plain, expected):
    ib = FakeIB()
    ib.values["SettledCash"].value = plain
    dated = Row(account=ACCOUNT, currency="USD", modelCode="", tag="SettledCashByDate",
                value="20261208:960|20261209:950")
    ib.values["first"] = ib.values["second"] = dated
    assert collect(ib).settled_cash_usd == expected
    dated.value = "20261208:960 trailing"
    with pytest.raises(ValueError):
        collect(ib)


@pytest.mark.parametrize("tag", ["$LEDGER-CashBalance", "$LEDGER-NetLiquidationByCurrency", "SettledCashByDate"])
def test_paper_ledger_rejects_mixed_scope_and_conflicts(tag):
    ib = FakeIB()
    ib.paper_ledger()
    rows = ib.accountValues()
    original = ib.values[tag, "USD"]
    for change in (dict(account="other"), dict(modelCode="subset"),
                   dict(value="20261208:900" if tag == "SettledCashByDate" else "900")):
        with pytest.raises(ValueError):
            _usd_values([*rows, Row(**(vars(original) | change))], ACCOUNT, NOW, True)
    foreign = Row(**(vars(ib.values["$LEDGER-CashBalance", "USD"]) | dict(currency="EUR")))
    values, _ = _usd_values([*rows, *rows, foreign], ACCOUNT, NOW, True)
    assert values["foreign"] and values["TotalCashValue"] == 1000


def test_prefixed_loss_reaches_guard(tmp_path):
    ib = FakeIB()
    ib.paper_ledger()
    clock = NOW
    guard = make_guard(tmp_path, lambda: clock)
    assert not guard.initialize(approval_id=config().limits.approval_id, facts=collect(ib).risk).reasons
    clock += timedelta(seconds=1)
    ib.values["$LEDGER-RealizedPnL", "USD"].value = "-60"
    facts = collect(ib, now=clock).risk
    assert facts.loss.realized_pnl_since_start == -60
    assert "MAX_LOSS_REACHED" in guard.observe_pilot_risk(facts=facts).reasons


@pytest.mark.parametrize("balance", ["1000", "50"])
def test_paper_schedule_limits_approved_buy(monkeypatch, balance):
    from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import run_pilot_rehearsal
    from tests.pilot_live_support import Harness

    pilot = Harness(monkeypatch, paper=True, smoke_complete=True)
    pilot.ib.paper_ledger()
    pilot.initialize()
    pilot.ib.on_qualify = lambda: setattr(pilot.ib.values["$LEDGER-CashBalance", "USD"], "value", balance)
    receipt = run_pilot_rehearsal(runtime=pilot.runtime, signal_date=DAY)
    if balance == "50":
        assert "PILOT_SETTLED_CASH" in receipt.reasons and not pilot.ib.writes
        return
    assert receipt.status == "completed", receipt.reasons
    [(_, order)] = pilot.ib.writes
    assert (order.account, order.action, order.totalQuantity, order.lmtPrice) == (ACCOUNT, "BUY", 2, 50)


@pytest.mark.parametrize("accounts", [[], ["other"], [ACCOUNT, "other"]])
def test_requires_positive_single_account_identity(accounts):
    ib = FakeIB()
    ib.accounts = accounts
    with pytest.raises(ValueError):
        collect(ib)
    assert not ib.refreshes


@pytest.mark.parametrize("tag,field,value", [
    ("RealizedPnL", "observed_at", NOW - timedelta(seconds=1)),
    ("NetLiquidation", "as_of", NOW + timedelta(seconds=1)),
    ("UnrealizedPnL", "account", "other"), ("RealizedPnL", "currency", "EUR"),
    ("NetLiquidation", "modelCode", "subset"), ("SettledCash", "value", "-1"),
    ("TotalCashValue", "value", "NaN"),
])
def test_bad_or_mixed_native_evidence_is_refused(tag, field, value):
    ib = FakeIB()
    setattr(ib.values[tag], field, value)

    # Deliver foreign rows too. The standard synthetic refresh filters them out.
    def refresh(account):
        for row in ib.accountValues():
            ib.accountValueEvent.emit(row)

    ib.reqAccountUpdates = refresh
    with pytest.raises(ValueError):
        collect(ib)
    assert not ib.RaiseRequestErrors and ib.RequestTimeout == 0


def test_no_cached_cash_or_missing_execution_response():
    ib = FakeIB()
    ib.reqAccountUpdates = lambda account: None
    with pytest.raises(ValueError):
        collect(ib)
    ib.reqExecutions = lambda request: None
    with pytest.raises(RuntimeError):
        collect(ib)


def test_unusable_loss_value_preserves_nav_but_cash_is_still_required():
    ib = FakeIB()
    ib.values["RealizedPnL"].value = "NaN"
    facts = collect(ib).risk
    assert not facts.loss.reconciled and facts.loss.realized_pnl_since_start.is_nan()
    assert facts.loss.nav_usd == facts.exposure.nav_usd == 1000
    del ib.values["TotalCashValue"]
    with pytest.raises(ValueError, match="PILOT_FACTS_INCOMPLETE"):
        collect(ib)


@pytest.mark.parametrize("first,second", [("NaN", "-60"), ("-60", "NaN"), ("-60", "-60.00")])
def test_duplicate_pnl_keeps_valid_evidence(first, second):
    ib = FakeIB()
    ib.dual_updates("RealizedPnL", first, second)
    facts = collect(ib).risk
    assert facts.loss.reconciled
    assert facts.loss.realized_pnl_since_start == facts.account.realized_pnl == -60


def test_conflicting_valid_pnl_is_refused():
    ib = FakeIB()
    ib.dual_updates("RealizedPnL", "-60", "-61")
    with pytest.raises(ValueError, match="PILOT_FACTS_INCOMPLETE"):
        collect(ib)


def test_sale_during_order_read_invalidates_unstamped_native_position():
    ib = FakeIB()
    ib.positions = [Position(ACCOUNT, Stock("QLD", "SMART", "USD"), 1, 50)]

    def sell_during_read():
        ib.positions.clear()
        ib.executions = [fill(side="SLD")]
        ib.values["TotalCashValue"].value = "1049.75"
        return []

    ib.reqAllOpenOrders = sell_during_read
    with pytest.raises(ValueError, match="PILOT_FACTS_INCOMPLETE"):
        collect(ib)
    assert ib.refreshes == 1 and not ib.RaiseRequestErrors and ib.RequestTimeout == 0


@pytest.mark.parametrize("change", ["order", "execution"])
def test_change_during_account_refresh_invalidates_snapshot(change):
    ib = FakeIB()
    ib.active = [trade("BUY")]
    ib.executions = [fill()]
    ib.values["TotalCashValue"].value = "949.75"
    refresh = ib.reqAccountUpdates

    def refresh_with_change(account):
        refresh(account)
        if change == "order":
            ib.active[0].order.lmtPrice += 1
        else:
            ib.executions[0].execution.execId = "exec-b"
            ib.executions[0].commissionReport.execId = "exec-b"

    ib.reqAccountUpdates = refresh_with_change
    with pytest.raises(ValueError, match="PILOT_FACTS_INCOMPLETE"):
        collect(ib)
    assert ib.refreshes == 1


def test_partial_working_buys_sells_and_local_unresolved_order():
    ib = FakeIB()
    ib.positions = [Row(account=ACCOUNT, contract=STOCK, position=3, avgCost=52)]
    ib.active = [trade("BUY")]
    ib.cached = [*ib.active, trade("SELL")]
    ib.executions = [fill(price=48, fee=0), fill("exec-b", price=48, side="SLD", fee=0)]
    prior = replace(PRIOR, positions={"QLD": 3})
    snapshot = collect(ib, baseline=prior)
    facts = snapshot.risk
    assert facts.loss.reconciled
    assert facts.exposure.holdings == {"QLD": 3}
    assert facts.account.sellable == {"QLD": 1}
    assert facts.account.deployed_capital == 3 * 52 + 96
    assert [(o.order_key, o.quantity, o.notional_bound) for o in facts.exposure.working] == [
        ("buy-key", 2, 96), ("sell-key", 2, 100),
    ]
    assert snapshot.available_settled_cash_usd == 990 - 96 - 2 - 2 - 1
    ib.active[0].orderStatus.remaining = 1
    with pytest.raises(ValueError):
        collect(ib, baseline=prior)


def test_refuse_missing_execution_coverage_or_other_account():
    ib = FakeIB()
    ib.active = [trade("BUY")]
    with pytest.raises(ValueError):
        collect(ib)
    ib.active = []
    ib.reports = [fill()]
    with pytest.raises(ValueError):
        collect(ib)
    ib.executions = [fill()]
    ib.executions[0].execution.acctNumber = "other"
    with pytest.raises(ValueError):
        collect(ib)


def test_overnight_fill_belongs_to_next_broker_day_only_from_20_et():
    ib = FakeIB()
    execution = fill()
    ib.executions = [execution]
    execution.execution.time = NOW.replace(hour=1)
    facts = collect(ib).risk
    assert facts.exposure.filled_turnover_usd == 50 and facts.loss.reconciled
    execution.execution.time -= timedelta(seconds=1)
    with pytest.raises(ValueError):
        collect(ib)


def test_cash_interval_across_broker_day_does_not_inflate_daily_turnover():
    ib = FakeIB()
    boundary = NOW.replace(hour=1)
    prior = replace(PRIOR, observed_at=boundary - timedelta(seconds=2))
    ib.execution_start = "20261208 00:59:58 UTC"
    ib.executions = [fill(), fill("exec-b", price=48, side="SLD")]
    ib.executions[0].execution.time = boundary - timedelta(seconds=1)
    ib.executions[1].execution.time = boundary
    ib.values["TotalCashValue"].value = "997.50"
    facts = collect(ib, baseline=prior, now=boundary).risk
    assert facts.loss.reconciled
    assert facts.exposure.filled_turnover_usd == 48
    assert [f.execution_id for f in facts.fills] == ["exec-b"]


def test_native_fill_dedup_gross_turnover_and_incremental_cash_after_commission():
    ib = FakeIB()
    ib.executions = [fill(), fill(), fill("exec-b", price=48, side="SLD")]
    ib.values["TotalCashValue"].value = "997.50"
    snapshot = collect(ib)
    assert snapshot.risk.loss.reconciled and snapshot.risk.exposure.reconciled
    assert snapshot.risk.exposure.filled_turnover_usd == 98
    assert [f.execution_id for f in snapshot.risk.fills] == ["exec-a", "exec-b"]
    for row in ib.executions[:2]:
        row.execution.time = PRIOR.observed_at
    prior = replace(PRIOR, execution_ids=frozenset({"exec-a"}), cash_usd=D("949.75"),
                    positions={"QLD": 1})
    assert collect(ib, baseline=prior).risk.loss.reconciled
    ib.executions.append(fill(price=49))
    with pytest.raises(ValueError):
        collect(ib)


def test_missing_commission_never_assumed_free_and_unknown_order_not_reconciled():
    ib = FakeIB()
    ib.positions = [Row(account=ACCOUNT, contract=STOCK, position=1, avgCost=50)]
    ib.executions = [fill()]
    ib.executions[0].commissionReport = Row(execId="")
    ib.values["TotalCashValue"].value = "950"
    snapshot = collect(ib)
    assert not snapshot.risk.loss.reconciled and snapshot.cash_event_reason == "invalid_fill"
    ib.reports = [fill()]
    ib.values["TotalCashValue"].value = "949.75"
    facts = collect(ib, order_keys={}).risk
    assert facts.loss.reconciled and not facts.exposure.reconciled
    assert facts.exposure.filled_turnover_usd == 50


DIVIDEND = f'''<CashTransaction accountId="{ACCOUNT}" currency="USD" symbol="QLD"
    dateTime="20261208;145959" transactionID="div" type="Dividends" amount="1.20"/>'''
TAX = f'''<CashTransaction accountId="{ACCOUNT}" currency="USD" symbol="QLD"
    dateTime="20261208;150000" transactionID="tax" type="Withholding Tax" amount="-0.30"/>'''


@pytest.mark.parametrize(("tax", "cash"), [("", "950.95"), (TAX, "950.65")])
def test_dividend_and_tax_with_one_deduplicated_buy(tax, cash):
    ib = FakeIB()
    prior = replace(PRIOR, positions={"QLD": 2})
    ib.positions = [Row(account=ACCOUNT, contract=STOCK, position=3, avgCost=50)]
    ib.executions = [fill(), fill()]
    ib.values["TotalCashValue"].value = cash
    events = f"<CashTransactions>{DIVIDEND}{tax}</CashTransactions>"
    snapshot = collect(ib, baseline=prior, flex_report=report(end="20261208", events=events))
    assert snapshot.risk.loss.reconciled and snapshot.cash_event_reason is None
    assert snapshot.risk.exposure.filled_turnover_usd == 50
    assert snapshot.risk.loss.day_net_flow_usd == 0


def test_split_requires_broker_evidence_even_when_cash_is_unchanged():
    ib = FakeIB()
    prior = replace(PRIOR, positions={"QLD": 2})
    ib.positions = [Row(account=ACCOUNT, contract=STOCK, position=4, avgCost=52)]
    unexplained = collect(ib, baseline=prior)
    assert unexplained.cash_event_reason == "position_mismatch"
    assert not unexplained.risk.loss.reconciled

    events = f'''<CorporateActions><CorporateAction accountId="{ACCOUNT}" currency="USD"
        symbol="QLD" dateTime="20261208;150000" transactionID="split" type="FS"
        description="QLD SPLIT 2 FOR 1" quantity="2"/></CorporateActions>'''
    snapshot = collect(ib, baseline=prior, flex_report=report(end="20261208", events=events))
    assert snapshot.risk.loss.reconciled and snapshot.cash_event_reason is None
    assert snapshot.risk.exposure.holdings == snapshot.risk.account.sellable == {"QLD": 4}
    assert snapshot.risk.account.deployed_capital == 4 * 52
    assert prior.positions == {"QLD": 2}


def test_dividend_cannot_override_missing_flex_coverage_or_deposit():
    ib = FakeIB()
    prior = replace(PRIOR, positions={"QLD": 1})
    ib.positions = [Row(account=ACCOUNT, contract=STOCK, position=1, avgCost=50)]
    ib.values["TotalCashValue"].value = "1001.20"
    events = f"<CashTransactions>{DIVIDEND}</CashTransactions>"
    assert not collect(ib, baseline=prior).risk.loss.reconciled
    assert collect(ib, baseline=prior, flex_report=report(end="20261208", events=events)).risk.loss.reconciled
    for missing in (report("", events=events), report(end="20261206", events=events)):
        snapshot = collect(ib, baseline=prior, flex_report=missing)
        assert snapshot.cash_event_reason is None and not snapshot.risk.loss.reconciled
    deposit = report(f'''<StmtFunds><StatementOfFundsLine activityCode="DEP" accountId="{ACCOUNT}"
        transactionID="flow-a" amount="1.20" currency="USD" date="20261208"/></StmtFunds>''',
        end="20261208", events=events)
    loss = collect(ib, baseline=prior, flex_report=deposit).risk.loss
    assert not loss.reconciled and loss.day_net_flow_usd == loss.pilot_net_flow_usd == D("1.20")


def make_guard(tmp_path, now):
    limits = config().limits
    session = AccountSubmissionSession(
        ExecutionMarkerStore(local_dir=tmp_path), broker=BINDING.broker, account_id=ACCOUNT,
        owner_id="owner", profile="pilot", intent_id="a" * 64, release_id="b" * 64,
    )
    return PilotReservationGuard(
        session=session, limits=limits, load_record=lambda: CAP,
        state_store=FilePilotCapStateStore(tmp_path / "cap"), now=now,
        initialized_store=FilePilotCapStateStore(tmp_path / "initialized"),
        max_observation_gap=timedelta(minutes=2),
    )


@pytest.mark.parametrize("nav", ["0", "-1"])
def test_nonpositive_nav_reaches_both_risk_views(nav):
    ib = FakeIB()
    ib.dual_updates("NetLiquidation", nav, nav)
    facts = collect(ib).risk
    assert facts.loss.nav_usd == facts.exposure.nav_usd == D(nav)


@pytest.mark.parametrize("first,second", [("0", "940"), ("940", "0"), ("940", "-1"), ("960", "940")])
def test_conflicting_nav_preserves_loss_latches_and_stops_evidence(tmp_path, first, second):
    clock = NOW
    guard = make_guard(tmp_path, lambda: clock)
    ib = FakeIB()
    assert not guard.initialize(approval_id=config().limits.approval_id, facts=collect(ib).risk).reasons
    clock += timedelta(seconds=1)
    ib.dual_updates("NetLiquidation", first, second)
    ib.values["RealizedPnL"].value = "-60"
    facts = collect(ib, now=clock).risk
    assert not facts.loss.reconciled
    assert facts.loss.nav_usd == facts.exposure.nav_usd == min(D(first), D(second))
    stopped = guard.observe_pilot_risk(facts=facts)
    assert {"PILOT_DAILY_LOSS_LATCHED", "MAX_LOSS_REACHED", "PILOT_LOSS_EVIDENCE_STOP"} <= set(stopped.reasons)
    state = make_guard(tmp_path, lambda: clock).read_state()
    assert state.daily_latched_at == state.max_loss_latched_at == state.loss_evidence_stopped_at == clock
    assert state.last_gap_at is None


@pytest.mark.parametrize("missing", ["RealizedPnL", "UnrealizedPnL", "NetLiquidation"])
@pytest.mark.parametrize("duplicate_invalid", [False, True])
def test_remaining_loss_evidence_latches_both_limits_across_rebound(tmp_path, missing, duplicate_invalid):
    clock = NOW
    guard = make_guard(tmp_path, lambda: clock)
    ib = FakeIB()
    assert not guard.initialize(approval_id=config().limits.approval_id, facts=collect(ib).risk).reasons
    clock += timedelta(seconds=1)
    breached_at = clock
    if duplicate_invalid:
        ib.dual_updates(missing, "NaN", "NaN")
    else:
        del ib.values[missing]
    if missing == "NetLiquidation":
        ib.values["RealizedPnL"].value = "-60"
    else:
        ib.values["NetLiquidation"].value = "940"
    facts = collect(ib, now=clock).risk
    assert not facts.loss.reconciled
    if missing == "NetLiquidation":
        assert facts.loss.nav_usd.is_nan() and facts.exposure.nav_usd.is_nan()
    elif missing == "RealizedPnL":
        assert facts.loss.nav_usd == facts.exposure.nav_usd == 940
        assert facts.loss.realized_pnl_since_start.is_nan() and isnan(facts.account.realized_pnl)
    else:
        assert facts.loss.unrealized_pnl_since_start.is_nan() and isnan(facts.account.unrealized_pnl)
    stopped = guard.observe_pilot_risk(facts=facts)
    locks = {"PILOT_DAILY_LOSS_LATCHED", "MAX_LOSS_REACHED"}
    assert locks | {"PILOT_LOSS_EVIDENCE_STOP"} <= set(stopped.reasons)
    state = guard.read_state()
    assert state.daily_latched_at == state.max_loss_latched_at == breached_at
    assert state.loss_evidence_stopped_at == breached_at

    clock += timedelta(seconds=1)
    guard = make_guard(tmp_path, lambda: clock)
    recovered = collect(FakeIB(), now=clock).risk
    assert recovered.loss.nav_usd == 1000 and recovered.loss.reconciled
    assert locks <= set(guard.observe_pilot_risk(facts=recovered).reasons)
    state = guard.read_state()
    assert state.daily_latched_at == state.max_loss_latched_at == breached_at


@pytest.mark.parametrize("capabilities", ["PORTFOLIO MARGIN", None])
def test_guard_rejects_disallowed_capability(tmp_path, capabilities):
    clock = NOW
    guard = make_guard(tmp_path, lambda: clock)
    ib = FakeIB()
    assert not guard.initialize(approval_id=config().limits.approval_id, facts=collect(ib).risk).reasons
    clock += timedelta(seconds=1)
    facts = collect(ib, now=clock, flex_report=report(capabilities=capabilities)).risk
    assert not facts.loss.reconciled
    assert "PILOT_LOSS_EVIDENCE_STOP" in guard.observe_pilot_risk(facts=facts).reasons


def test_guard_stops_unexplained_cash_then_recovers_from_clean_snapshot(tmp_path):
    ib = FakeIB()
    clock = NOW
    guard = make_guard(tmp_path, lambda: clock)
    assert not guard.initialize(approval_id=config().limits.approval_id, facts=collect(ib).risk).reasons
    ib.values["TotalCashValue"].value = "999.99"
    clock += timedelta(seconds=1)
    snapshot = collect(ib, now=clock)
    assert snapshot.cash_event_reason == "cash_mismatch" and not snapshot.risk.loss.reconciled
    stopped = guard.observe_pilot_risk(facts=snapshot.risk)
    assert "PILOT_LOSS_EVIDENCE_STOP" in stopped.reasons
    assert guard.read_state().loss_evidence_stopped_at == clock
    ib.values["TotalCashValue"].value = "1000"
    clock += timedelta(seconds=1)
    assert not guard.observe_pilot_risk(facts=collect(ib, now=clock).risk).reasons
    assert guard.read_state().loss_evidence_stopped_at is None
