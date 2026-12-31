"""Read-only IB pilot facts. No cached balance or inferred opening baseline."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_CEILING
from typing import Any
from zoneinfo import ZoneInfo

from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotAccountFacts
from quant_platform_kit.common.pilot_reservations import PilotFill, PilotRiskFacts
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardRejected
from quant_platform_kit.risk.pilot_execution_limits import (
    PilotExposureFacts, PilotLossFacts, PilotQuote, PilotReservation,
)
from quant_platform_kit.risk.pilot_live_cap import exact_decimal

from ._execution_settled_cash import _CASH_CAP_TAGS, _SETTLED_TAGS, _settled_amount
from .v2_pilot_broker_reads import _load_recent_executions, _settled_cash_for_currency, load_read_only_open_trades
from .ibkr_flex_ledger import build_flex_ledger
from .ibkr_flex_source import FlexReport
from .v2_pilot_cash_events import PilotFill as CashEventFill
from .v2_pilot_cash_events import reconcile_cash_events
from .v2_pilot_config import PilotRuntimeConfig
from .v2_pilot_pricing import limit_price

_ET = ZoneInfo("America/New_York")
_ZERO = Decimal(0)
_LOSS_TAGS = {"NetLiquidation", "RealizedPnL", "UnrealizedPnL"}
_TAGS = _LOSS_TAGS | {"TotalCashValue", "SettledCash"}
# QPK rejects non-finite evidence independently for NAV and P&L.
_MISSING = Decimal("NaN")
# Account-scoped (permId, clientId, orderId) -> original QPK reservation key.
OrderKeys = Mapping[tuple[int, int, int], str]


@dataclass(frozen=True)
class PilotBaseline:
    """Protected reconciled inputs. Roll the realized offset at broker resets."""

    account_id: str
    pilot_start: date
    trade_date: date
    day_start_nav_usd: Decimal
    realized_offset_usd: Decimal
    initial_unrealized_usd: Decimal
    flex_through: date  # latest completed statement date expected by the caller
    observed_at: datetime  # in the configured Flex time zone for local event timestamps
    cash_usd: Decimal
    positions: Mapping[str, int]
    execution_ids: frozenset[str]  # this broker day's fills already in cash_usd
    ledger: dict | None = None
    last_held: Mapping[str, date] = field(default_factory=dict)

    @property
    def flow(self):
        return Decimal(self.ledger["flow"]) if self.ledger else _ZERO


@dataclass(frozen=True)
class PilotSnapshot:
    risk: PilotRiskFacts
    cash_usd: Decimal
    settled_cash_usd: Decimal
    # Deduct any uncovered local reservations before sizing a new buy.
    available_settled_cash_usd: Decimal
    cash_event_reason: str | None
    # Executions still lacking a commission report; the caller may wait and read again before using the facts.
    unreported: tuple[str, ...] = ()
    costs: Mapping[str, Decimal] = field(default_factory=dict)

    sizing_nav: Decimal | None = None
    outside: bool = False
    held_cash: Decimal = _ZERO
    preview_history: dict | None = None

    def with_quotes(self, quotes: Mapping[str, PilotQuote]) -> PilotSnapshot:
        exposure = replace(self.risk.exposure, quotes=quotes)
        capital = _capital(exposure.holdings, self.costs, quotes)
        buys = sum((p.notional_bound for p in exposure.working if p.side == "buy"), _ZERO)
        account = replace(self.risk.account, deployed_capital=capital + buys)
        return replace(self, risk=replace(self.risk, account=account, exposure=exposure))


def _require(ok: object) -> None:
    if not ok:
        raise ValueError("PILOT_FACTS_INCOMPLETE")


def _number(value: Any) -> Decimal:
    return exact_decimal(Decimal(value) if isinstance(value, str) else value, "pilot_fact")


def _shares(value: Any) -> Decimal:
    qty = _number(value)
    _require(qty >= 0 and qty == qty.to_integral_value())
    return qty


def _check_observation(row: Any, now: datetime) -> None:
    _require(not getattr(row, "stale", False))
    for stamp in ("as_of", "observed_at"):
        _require(getattr(row, stamp, now) == now)


def _loss_values(rows, account, now):
    """Read only what the loss checks need: a broken cash feed cannot give spending authority or erase a loss."""
    values = {}
    for row in rows:
        tag = row.tag.removeprefix("$LEDGER-")
        if tag == "NetLiquidationByCurrency":
            tag = "NetLiquidation"
        if tag in _LOSS_TAGS and row.account == account and not row.modelCode and row.currency == "USD":
            try:
                _check_observation(row, now)
            except ValueError:
                continue
            _merge(values, tag, row.value, True)
    return dict.fromkeys(_TAGS, _MISSING) | values


def _account_values(
    ib: Any, account: str, now: datetime, record: Callable | None, automatic=False, outside=False, bridge=None,
) -> tuple[dict[str, Decimal], bool]:
    # Observe the very same bounded account download as the native cash check.
    # ib_insync AccountValue has no timestamp. Never synthesize simultaneity
    # from separate cache reads. Honor explicit timestamps on stamped feeds.
    rows = []

    def observe(row: Any) -> None:
        rows.append(row)

    ib.accountValueEvent.connect(observe)
    try:
        settled = _settled_cash_for_currency(ib, currency="USD", account_ids=(account,))
    finally:
        ib.accountValueEvent.disconnect(observe)
    try:
        values, consistent = _usd_values(rows, account, now, automatic)
    except (ValueError, ArithmeticError):
        if not automatic:
            raise
        values, consistent, settled = _loss_values(rows, account, now), False, None
    if automatic:
        if bridge:
            prior, executions = bridge
            traded = sum(f.net_cash for f in _interval_fills(executions, prior))
            values["movement"] = values["TotalCashValue"] - prior.cash_usd - traded
            values["result"] = (values["RealizedPnL"] + prior.realized_offset_usd
                                + values["UnrealizedPnL"] - prior.initial_unrealized_usd)
        if record:
            confirmed = record(dict(values, outside=Decimal(1)) if outside else values)
            if confirmed:
                values["confirmed"] = confirmed
    _require(settled is not None and (automatic or settled >= 0))
    _require(values["SettledCash"].is_finite() and values["TotalCashValue"].is_finite())
    return values, consistent


def _skip_currency(row, tag, account, automatic, values, now):
    if row.currency == "BASE":
        return True
    if tag == "CashBalance" or automatic and tag == "NetLiquidationByCurrency":
        _require(row.account == account and not row.modelCode)
        _check_observation(row, now)
        value = _number(row.value)
        if row.currency == "USD":
            _require(values.setdefault(tag, value) == value)
        elif value:
            _require(automatic)
            values["foreign"] = Decimal(1)
        return True
    if tag not in _TAGS | _SETTLED_TAGS:
        return True
    if automatic and row.currency != "USD":
        _require(row.account == account and not row.modelCode)
        if tag == "TotalCashValue" and _number(row.value):
            values["foreign"] = Decimal(1)
        return True
    return False


def _merge(values, tag, value, automatic) -> bool:
    try:
        amount = _settled_amount(tag, value) if tag in _SETTLED_TAGS else _number(value)
        if amount is None:
            raise ValueError("PILOT_FACTS_INCOMPLETE")
    except (ArithmeticError, ValueError):
        if tag not in _LOSS_TAGS:
            raise
        # Either subscription can supply the valid value before the refresh ends.
        return True
    if values.setdefault(tag, amount) == amount:
        return True
    _require(tag == "NetLiquidation" or automatic and tag in _LOSS_TAGS)
    # Keep the largest observable loss for QPK even on a disputed refresh.
    # A disputed result is unknown: the equity of the same sample is settled later.
    values[tag] = min(values[tag], amount) if tag == "NetLiquidation" else _MISSING
    return False


def _usd_values(rows, account, now, automatic):
    values = {}
    nav_consistent = True
    for row in rows:
        tag = row.tag.removeprefix("$LEDGER-")
        if _skip_currency(row, tag, account, automatic, values, now):
            continue
        _require(row.account == account and row.currency == "USD" and not row.modelCode)
        _check_observation(row, now)
        nav_consistent &= _merge(values, tag, row.value, automatic)
    if "SettledCashByDate" in values:
        # The schedule can exceed the cash ledger by a fraction of a cent.
        caps = _SETTLED_TAGS | _CASH_CAP_TAGS
        values["SettledCash"] = min(values[tag] for tag in caps if tag in values)
        del values["SettledCashByDate"]
    if "NetLiquidationByCurrency" in values:
        values["NetLiquidation"] = values.pop("NetLiquidationByCurrency")
    balance = values.pop("CashBalance", None)
    if automatic and balance is not None:
        values["TotalCashValue"] = balance
    if not automatic:
        _require("TotalCashValue" in values and "SettledCash" in values and values["SettledCash"] >= 0)
    for tag in _TAGS:
        values.setdefault(tag, _MISSING)
    return values, nav_consistent


def _symbol(contract: Any, config: PilotRuntimeConfig) -> str:
    _require(contract.secType == "STK" and contract.currency == "USD")
    _require(contract.symbol in config.limits.allowed_symbols or bool(config.limits.books))
    return contract.symbol


def _positions(rows: Any, config: PilotRuntimeConfig, now: datetime) -> dict[str, tuple[Decimal, Decimal]]:
    _require(isinstance(rows, (tuple, list)))
    positions = {}
    for row in rows:
        _require(row.account == config.account_id)
        _check_observation(row, now)
        qty = _shares(row.position)
        if not qty:
            continue
        symbol = _symbol(row.contract, config)
        cost = _number(row.avgCost)
        _require(symbol not in positions and cost >= 0)
        positions[symbol] = (qty, cost)
    return positions


def _order_key(row: Any, keys: OrderKeys) -> str:
    identity = (row.permId, row.clientId, row.orderId)
    return keys.get(identity) or f"external/{row.permId}/{row.clientId}/{row.orderId}"


def _working(
    trades: tuple[Any, ...], config: PilotRuntimeConfig, day: date,
    keys: OrderKeys, quotes: Mapping[str, PilotQuote], now: datetime,
) -> dict[str, tuple[PilotReservation, Decimal, str]]:
    working = {}
    for trade in trades:
        order, status = trade.order, trade.orderStatus
        _check_observation(status, now)
        _require(order.account == config.account_id and order.orderType == "LMT")
        _require(order.tif == "DAY" and not order.outsideRth)
        symbol = _symbol(trade.contract, config)
        key = _order_key(order, keys)
        remaining = _shares(status.remaining)
        filled = _shares(status.filled)
        _require(remaining > 0 and remaining + filled == _shares(order.totalQuantity))
        side = order.action.lower()
        limit = _number(order.lmtPrice)
        _require(limit > 0 and side in ("buy", "sell"))
        price = limit
        if side == "sell":
            quote = quotes[symbol]
            _require(quote.symbol == symbol and quote.currency == "USD")
            price = max(limit, _number(quote.ask))
        bound = (remaining * price).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
        item = PilotReservation(key, config.limits.cap_record.binding.account_key, day,
                                symbol, side, remaining, limit, bound)
        evidence = (item, filled, getattr(status, "status", ""))
        _require(working.setdefault(key, evidence) == evidence)
    return working


def _recent_executions(ib, account, start):
    from ib_insync import ExecutionFilter

    request = ExecutionFilter(acctCode=account, time=start.astimezone(timezone.utc).strftime("%Y%m%d %H:%M:%S UTC"))
    return _load_recent_executions(ib, execution_filter=request, require_response=True)


def _executions(
    ib: Any, config: PilotRuntimeConfig, prior: PilotBaseline | None, now: datetime, keys: OrderKeys,
    day_start: datetime, include_overnight: bool = False,
) -> dict[str, tuple[PilotFill, str, str, datetime, Decimal | None, tuple[int, int, int, str]]]:
    # An interval spanning 20:00 ET needs earlier fills for cash only.
    start = (min(day_start, prior.observed_at) if prior else day_start).replace(microsecond=0)
    rows = _recent_executions(ib, config.account_id, start)
    # ib_insync attaches commissions to the first Fill instance, which may
    # predate reqExecutions. A roll also checks retained overnight fills.
    cached = [f for f in ib.fills() if f.execution.acctNumber == config.account_id and f.execution.time >= start]
    reports = {f.execution.execId: f.commissionReport for f in cached}
    if include_overnight:
        # A continuous session retains live deliveries across the history reset.
        midnight = datetime.combine(now.astimezone(_ET).date(), time.min, _ET)
        rows += tuple(f for f in cached if f.execution.time < midnight)

    if config.limits.books:
        # A conversion is cash evidence only. Its USD leg must still reconcile
        # to the statement, and an unbooked credit cannot fund an order.
        currencies = {r.execution.execId for r in rows if r.contract.secType == "CASH"
                      and r.execution.acctNumber == config.account_id and not getattr(r.execution, "orderRef", "")}
        rows = [r for r in rows if r.execution.execId not in currencies]
        reports = {eid: report for eid, report in reports.items() if eid not in currencies}
    unique = _execution_rows(config, now, keys, start, rows, reports)
    _require((prior is None or prior.execution_ids <= unique.keys()) and reports.keys() <= unique.keys())
    return unique


def _execution_rows(config, now, keys, start, rows, reports):
    unique = {}
    for row in rows:
        ex = row.execution
        _require(ex.acctNumber == config.account_id and start <= ex.time <= now)
        symbol = _symbol(row.contract, config)
        eid = ex.execId
        _require(isinstance(eid, str) and bool(eid.strip()) and ex.side in ("BOT", "SLD"))
        qty, price = _shares(ex.shares), _number(ex.price)
        _require(qty > 0 and price > 0)
        fill = PilotFill(eid, _order_key(ex, keys), qty, qty * price)
        report = row.commissionReport
        if not report.execId:
            report = reports.get(eid, report)
        fee = None
        if report.execId:
            _require(report.execId == eid and report.currency == "USD")
            fee = _number(report.commission)
        identity = (ex.permId, ex.clientId, ex.orderId, getattr(ex, "orderRef", ""))
        evidence = (fill, symbol, ex.side, ex.time, fee, identity)
        if eid in unique:
            _require(unique[eid] == evidence)
            continue
        unique[eid] = evidence
    return unique


def allowed_capabilities(account_id: str) -> frozenset[str]:
    """Return allowed Flex account capabilities (paper DU* allows MARGIN under settled-cash guards; live requires CASH)."""
    return frozenset({"CASH", "MARGIN"}) if account_id.startswith("DU") else frozenset({"CASH"})


def _flows(report: FlexReport, prior: PilotBaseline) -> tuple[Decimal, Decimal, bool]:
    ledger = build_flex_ledger(report, expected_account_ids=[prior.account_id])
    _require(ledger["currency"] == "USD")
    flows = ledger["external_flow_facts"]
    if flows.get("status") != "available" or flows.get("coverage") != "reported":
        return _ZERO, _ZERO, False
    period = flows["period"]
    clean = (ledger.get("account_capabilities") in allowed_capabilities(prior.account_id)
             and period["from"] <= prior.flex_through.isoformat() <= period["to"])
    if prior.ledger is not None:
        return _ZERO, prior.flow, clean and period["to"] == prior.flex_through.isoformat()
    day = total = _ZERO
    for entry in flows["records"]:
        effective = date.fromisoformat(entry["effective_date"])
        if prior.pilot_start <= effective <= prior.trade_date:
            _require(entry["currency"] == "USD")
            clean = False  # Even offsetting transfers violate the no-flow approval.
            amount = _number(entry["amount"])
            total += amount
            if effective == prior.trade_date:
                day += amount
    return day, total, clean


def _check_window(ib: Any, config: PilotRuntimeConfig, baseline: PilotBaseline, now: datetime) -> datetime:
    account, limits = config.account_id, config.limits
    day = baseline.trade_date
    _require(tuple(ib.managedAccounts()) == (account,) and baseline.account_id == account)
    _require(baseline.pilot_start <= day and baseline.observed_at <= now and now.utcoffset() is not None)
    _require(limits.cap_record.signed_at <= now and (limits.books or now < limits.cap_record.valid_until))
    day_start = datetime.combine(day - timedelta(days=1), time(20), _ET)
    _require(day_start <= now < day_start + timedelta(days=1))
    return day_start


def _confirm_book(read_book: Any, book: Any, forward_fill) -> tuple[Any, bool]:
    """Only identical books can settle. Keep the loss sample on a failed read,
    a commission update or a verified fill in flight."""
    try:
        again = read_book()
    except Exception:
        return book, False
    if again == book:
        return book, True
    if forward_fill and forward_fill(book, again):
        return book, True  # The cycle holds this observation and stops before settlement.
    _require(again[:2] == book[:2] and again[2].keys() == book[2].keys()
             and all(row[:4] == again[2][eid][:4] for eid, row in book[2].items()))
    return book, False


def _read_account(
    ib: Any, config: PilotRuntimeConfig, baseline: PilotBaseline | None, now: datetime,
    quotes: Mapping[str, PilotQuote], order_keys: OrderKeys, day_start: datetime,
    include_overnight: bool = False, before_sample: Callable[[], Any] | None = None,
) -> tuple[Any, dict[str, Decimal], bool]:
    def read_book():
        # Freeze each response before the next request can update live IB objects.
        positions = _positions(ib.reqPositions(), config, now)
        orders = _working(load_read_only_open_trades(ib), config, day_start.date() + timedelta(days=1), order_keys, quotes, now)
        executions = _executions(ib, config, baseline, now, order_keys, day_start, include_overnight)
        return positions, orders, executions

    timeout, errors = ib.RequestTimeout, ib.RaiseRequestErrors
    try:
        ib.RequestTimeout = min(timeout, 10) if timeout > 0 else 10
        ib.RaiseRequestErrors = True
        try:
            book = read_book()
        except Exception as exc:
            if before_sample is None:
                raise
            raise SessionGuardRejected("PILOT_FACTS_INCOMPLETE") from exc
        outside = bool(book[0].keys() - config.limits.allowed_symbols)
        record = before_sample() if before_sample is not None else None
        values, nav_consistent = _account_values(
            ib, config.account_id, now, record, bool(config.limits.books), outside,
            (baseline, book[2]) if baseline and not include_overnight else None,
        )
        if after_download := getattr(ib, "after_download", None):
            after_download(values)
        book, stable = _confirm_book(read_book, book, getattr(ib, "forward_fill", None))
    finally:
        ib.RequestTimeout, ib.RaiseRequestErrors = timeout, errors
    return book, values, nav_consistent and stable


def _interval_fills(executions: Mapping[str, Any], baseline: PilotBaseline) -> list[CashEventFill]:
    interval_fills = []
    for fill, symbol, side, when, fee, _ in executions.values():
        if when <= baseline.observed_at or fill.execution_id in baseline.execution_ids:
            continue
        sign = 1 if side == "BOT" else -1
        net_cash = -sign * fill.notional_usd - fee if fee is not None else _MISSING
        interval_fills.append(CashEventFill(symbol, sign * int(fill.quantity), net_cash))
    return interval_fills


def _holdings_capital(
    shares: Mapping[str, int], positions: Mapping[str, tuple[Decimal, Decimal]],
    quotes: Mapping[str, PilotQuote],
) -> tuple[dict[str, Decimal], Decimal]:
    holdings = {s: Decimal(qty) for s, qty in shares.items()}
    return holdings, _capital(holdings, {s: positions[s][1] for s in holdings}, quotes)


def _capital(
    holdings: Mapping[str, Decimal], costs: Mapping[str, Decimal], quotes: Mapping[str, PilotQuote],
) -> Decimal:
    capital = _ZERO
    for symbol, qty in holdings.items():
        quote = quotes[symbol]
        price = _number(limit_price(quote))
        _require(quote.symbol == symbol and quote.currency == "USD" and price > 0)
        capital += qty * max(costs[symbol], price)
    return capital


def _sellable_buys(
    orders: Mapping[str, Any], fills: tuple[PilotFill, ...], holdings: Mapping[str, Decimal],
) -> tuple[dict[str, Decimal], Decimal]:
    sellable = dict(holdings)
    buys = _ZERO
    for order, filled, _ in orders.values():
        _require(filled == sum((f.quantity for f in fills if f.order_key == order.order_key), _ZERO))
        if order.side == "buy":
            buys += order.notional_bound
        else:
            _require(sellable.get(order.symbol, _ZERO) >= order.quantity)
            sellable[order.symbol] -= order.quantity
    return sellable, buys


def _build_risk(
    config: PilotRuntimeConfig, baseline: PilotBaseline, now: datetime,
    quotes: Mapping[str, PilotQuote], values: Mapping[str, Decimal], flags: tuple[bool, bool, bool],
    flows: tuple[Decimal, Decimal], parts: tuple[Any, ...],
) -> PilotRiskFacts:
    clean, nav_consistent, explained = flags
    day_flow, pilot_flow = flows
    fills, working, holdings, capital, buys, sellable = parts
    limits, day = config.limits, baseline.trade_date
    nav = values["NetLiquidation"]
    realized = values["RealizedPnL"] + _number(baseline.realized_offset_usd)
    unrealized = values["UnrealizedPnL"] - _number(baseline.initial_unrealized_usd)
    key = limits.cap_record.binding.account_key
    pending_costs = limits.fee_buffer_usd * len(working)
    account_facts = PilotAccountFacts(now, capital + buys, realized, unrealized, sellable)
    exposure = PilotExposureFacts(
        key, config.account_id, day, now, nav, holdings, quotes, working,
        sum((f.notional_usd for f in fills), _ZERO),
        reconciled=all(not item.order_key.startswith("external/") for item in (*fills, *working)),
    )
    loss = PilotLossFacts(
        key, "USD", now, day == baseline.pilot_start, baseline.day_start_nav_usd, nav,
        day_flow, pilot_flow, realized, unrealized, pending_costs, limits.fee_buffer_usd,
        reconciled=clean and explained and nav_consistent and all(values[tag].is_finite() for tag in _LOSS_TAGS),
    )
    return PilotRiskFacts(account_facts, exposure, loss, fills, baseline.observed_at)


def _consistent(values, limits, flow, explained):
    delta = values["NetLiquidation"] - limits.initial_nav_usd - flow
    result = values.get("result", _MISSING)
    if explained and delta.is_finite() and result.is_finite() and abs(delta - result) <= limits.pnl_tolerance_usd:
        return True
    # A lagging cash or NAV update must not trip either latch. Only a
    # separately corroborated investment result survives an unbooked flow.
    values["NetLiquidation"] = _MISSING
    residual = delta - result - values.get("movement", _MISSING)
    if not residual.is_finite() or abs(residual) > limits.pnl_tolerance_usd:
        values["UnrealizedPnL"] = _MISSING
    return False


def collect_pilot_facts(
    *,
    ib: Any,
    config: PilotRuntimeConfig,
    baseline: PilotBaseline,
    now: datetime,
    flex_report: FlexReport,
    quotes: Mapping[str, PilotQuote],
    order_keys: OrderKeys,
    before_sample: Callable[[], Any] | None = None,
) -> PilotSnapshot:
    """Read one account cycle. Advance cash and positions only after reconciliation.

    Quotes and order keys come from the trusted market reader and journal.
    """
    account, limits = config.account_id, config.limits
    day_start = _check_window(ib, config, baseline, now)
    day_flow, pilot_flow, clean = _flows(flex_report, baseline)
    book, values, nav_consistent = _read_account(
        ib, config, baseline, now, quotes, order_keys, day_start, before_sample=before_sample,
    )

    positions, orders, executions = book
    fills = tuple(fill for fill, _, _, when, _, _ in executions.values() if when >= day_start)
    interval_fills = _interval_fills(executions, baseline)

    cash, settled = values["TotalCashValue"], values["SettledCash"]
    shares = {symbol: int(qty) for symbol, (qty, _) in positions.items()}
    confirmed = values.get("confirmed", _ZERO)
    events = reconcile_cash_events(
        cash - _number(baseline.cash_usd) - confirmed,
        previous_at=baseline.observed_at, current_at=now.astimezone(baseline.observed_at.tzinfo),
        previous_positions=baseline.positions, current_positions=shares, fills=interval_fills,
        last_held=baseline.last_held,
        account_id=account, report=flex_report, funds=baseline.ledger and baseline.ledger["entries"],
    )
    if events.explained:
        shares.update(events.split_positions)

    working = tuple(item[0] for item in orders.values())
    if limits.books:
        shares = {s: q for s, q in shares.items() if s in limits.allowed_symbols}
        # Manual executions belong to the statement cash bridge only. Never
        # add them to journal turnover, even during a disputed observation.
        ours = tuple(f for f in fills if not f.order_key.startswith("external/"))
        clean = clean and len(ours) == len(fills)
        fills = ours
    holdings, capital = _holdings_capital(shares, positions, quotes)
    costs = {s: positions[s][1] for s in holdings}
    sellable, buys = _sellable_buys(orders, fills, holdings)
    if limits.books:
        day_flow += confirmed
        pilot_flow += confirmed
        nav_consistent = _consistent(values, limits, pilot_flow, events.explained) and nav_consistent
    risk = _build_risk(
        config, baseline, now, quotes, values, (clean, nav_consistent, events.explained),
        (day_flow, pilot_flow), (fills, working, holdings, capital, buys, sellable),
    )
    pending_costs = limits.fee_buffer_usd * len(working)
    available = settled - buys - limits.cash_reserve_usd - pending_costs - limits.fee_buffer_usd
    unreported = tuple(eid for eid, row in executions.items() if row[4] is None)
    if limits.books:
        available = min(available, cash - buys - limits.cash_reserve_usd - pending_costs - limits.fee_buffer_usd)
    return PilotSnapshot(risk, cash, settled, available, events.reason, unreported, costs,
                         outside=bool(positions.keys() - limits.allowed_symbols))
