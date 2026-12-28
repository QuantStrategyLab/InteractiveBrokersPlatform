"""Read the bound pilot account without an execution runtime or writer lease."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, localcontext
import re

from google.cloud import storage
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common._account_run_lease import _validate_record
from quant_platform_kit.common._pilot_loss_basis import _LossBasis
from quant_platform_kit.common._pilot_schedule import pnl
from quant_platform_kit.common._pilot_loss_lock import _DAILY, _unknown
from quant_platform_kit.common.execution_state import submission_binding_digest
from quant_platform_kit.common.jsonio import strict_json_loads
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard, _parse
from quant_platform_kit.ibkr.connection import connect_ib
from quant_platform_kit.risk.pilot_execution_limits import _CONTEXT
from quant_platform_kit.risk.pilot_live_cap import MAX_LOSS_REACHED, _parse_state, parse_pilot_cap_record

from .broker_reconciliation import load_read_only_open_trades
from .v2_paper_execute_route import _utc_now
from .v2_pilot_baseline import initialized, load, matches, require
from .v2_pilot_cash_events import reconcile_cash_events
from .v2_pilot_facts import _ET, _interval_fills, _read_account
from .v2_pilot_measurement import stable_book
from .v2_pilot_order_keys import PilotAttemptUnresolved, order_key_reader, order_readers
from .v2_pilot_status import _permit
from .v2_pilot_wiring import PilotWiring, connect_broker, read_gcs_object
from .v2_pilot_wiring_config import PilotDeployment


def _sample(fields, names, reason, read, *, sampled_at=None):
    sampled_at = sampled_at or _utc_now().isoformat()
    try:
        values = read()
    except Exception:
        values = {}
    for name in names:
        value = values.get(name)
        fields[name] = dict(value=value, reason=reason if value is None else None, sampled_at=sampled_at)


def _pilot_count(d: PilotDeployment, ib, orders, sampled_at: datetime):
    try:
        # Freeze the book before the identity reader can refresh IB's mutable Trade objects.
        identities = [(order.permId, order.clientId, order.orderId) for order in orders]
        keys = order_key_reader(d, ib, _utc_now, status_day=sampled_at.astimezone(_ET).date())()
        return sum(identity in keys for identity in identities), None, keys
    except PilotAttemptUnresolved:
        return None, "PILOT_ATTEMPT_UNRESOLVED", None
    except Exception:
        return None, "PILOT_ORDER_KEYS_UNAVAILABLE", None


def _reconciliation(wiring: PilotWiring, state, keys, now: datetime) -> str:
    """Replay the guard's fills against the pinned opening book without requesting quotes or a lease."""
    d = wiring.deployment
    saved, _ = load(d.namespace.baseline_state)
    if saved is None:
        raise ValueError
    require(saved.staged is None and saved.registration_sha256 == d.registration_sha256)
    b = saved.baseline
    require(b.account_id == d.namespace.account_id and saved.max_observation_gap == d.max_observation_gap)
    require(matches(b, state) and state.watermark <= now and state.approval_id == d.approval_id)
    require(not state.pending and not state.provisional_fills and initialized(d.namespace.capital_state))
    config = wiring.load_config(now)
    require(state.initial_nav_usd == config.limits.initial_nav_usd
            and _parse_state(state.guard).digest == config.limits.cap_record.digest)
    book, values, stable = _read_account(wiring.broker(), config, b, now, {}, keys, b.observed_at)
    positions, executions = stable_book(book, values, stable)
    require(values["NetLiquidation"] > 0 and all(row[4] is not None for row in executions.values()))
    require({eid: row[0] for eid, row in executions.items()} == {f.execution_id: f for f in state.fills})
    cash = reconcile_cash_events(
        values["TotalCashValue"] - b.cash_usd, previous_at=b.observed_at, current_at=now.astimezone(_ET),
        previous_positions=b.positions, current_positions={s: int(row[0]) for s, row in positions.items()},
        fills=_interval_fills(executions, b), account_id=b.account_id, report=None,
    )
    if cash.reason in ("position_mismatch", "cash_mismatch"):
        return "mismatch"
    require(cash.explained)
    pnl = values["RealizedPnL"] + b.realized_offset_usd + values["UnrealizedPnL"] - b.initial_unrealized_usd
    difference = abs(values["NetLiquidation"] - config.limits.initial_nav_usd - b.flow - pnl)
    # Cash, shares and fills match exactly. NAV and P&L get the tolerance that trading itself uses.
    return "mismatch" if difference > config.limits.pnl_tolerance_usd else "exact"


def _read_book(fields, main, d: PilotDeployment, state) -> None:
    reconciliation = "unknown"
    sampled_at = None
    try:
        session = connect_broker(
            connect_ib, host=main.get_ib_host(), port=main.IB_PORT, client_id=main.IB_CLIENT_ID,
            timeout=main.IB_CONNECT_TIMEOUT_SECONDS, readonly=True,
        )
        wiring = PilotWiring(d, read_gcs_object, session)
        ib = wiring.broker()
        try:
            wiring.read_identity()
            sampled_at = _utc_now()
            orders = [trade.order for trade in load_read_only_open_trades(ib)]
            if any(order.account != d.namespace.account_id for order in orders):
                raise ValueError
            count = len(orders)
            matched, reason, keys = _pilot_count(d, ib, orders, sampled_at)
            if state is not None and keys is not None and not count:
                try:
                    reconciliation = _reconciliation(wiring, state, keys, sampled_at)
                except Exception:
                    pass  # Preserve independent working-order counts on an incomplete account sample.
        finally:
            ib.disconnect()
    except Exception:
        reconciliation = "unknown"
        count = matched = None
        reason = "BROKER_BOOK_UNAVAILABLE"
    stamp = (sampled_at or _utc_now()).isoformat()
    fields["broker_reconciliation"] = dict(value=reconciliation, reason=None, sampled_at=stamp)
    fields["working_orders"] = dict(value=count, reason=reason if count is None else None, sampled_at=stamp)
    fields["pilot_working_orders"] = dict(value=matched, reason=reason, sampled_at=stamp)


def _guard(d: PilotDeployment, root: str):
    text, generation = GcsPilotCapStateStore(d.namespace.capital_state).load()
    with localcontext(_CONTEXT):
        state = _parse(text)
    if state.account_root != root or state.account_key != d.binding.account_key:
        raise ValueError
    return state, generation


def _attempt_counts(state, journal: dict) -> tuple[int, int]:
    attempts = journal["attempts"]
    unknown = {key for key, item in attempts.items() if item["certainty"] == "UNKNOWN"}
    unknown.update(_unknown(state, journal))
    unresolved = {key for key, item in attempts.items() if item["certainty"] != "TERMINAL"}
    unresolved.update(item.attempt_id for item in state.pending if item.attempt_id)
    return len(unknown), len(unresolved)


def _loss_locks(state, journal, stops) -> tuple[bool, bool]:
    # A failed guard write can leave loss evidence only in the journal.
    daily = state.daily_latched_at is not None
    cumulative = state.max_loss_latched_at is not None
    for sequence, _, day, day_stop, total_stop, losses in stops:
        _, raw = journal.get("pilot_stop_evidence", {}).get(sequence, (False, None))
        if raw and day == state.trade_date:
            basis = _LossBasis(**raw)
            if basis.start != state.day_start_nav_usd or basis.first_day is not state.first_day:
                day_stop = False
            with localcontext(_CONTEXT):
                losses = basis.measure(state.initial_nav_usd, state.day_start_nav_usd, state.first_day)
                if state.history:
                    value = pnl(basis, state.initial_nav_usd)
                    cumulative |= value is not None and value <= Decimal(state.history["floor"])
        breaches = PilotReservationGuard._accepted_breaches(state, losses)
        daily = daily or day_stop or _DAILY in breaches
        cumulative = cumulative or total_stop or MAX_LOSS_REACHED in breaches
    return daily, cumulative


def _risk(state, journal: dict) -> dict:
    if state.stop_sequence > journal["generation"]:
        raise ValueError
    stops = [row for row in journal.get("pilot_stops", ()) if row[0] > state.stop_sequence]
    daily, cumulative = _loss_locks(state, journal, stops)
    unknown, unresolved = _attempt_counts(state, journal)
    return dict(
        daily_locked=daily, cumulative_locked=cumulative,
        review_required=any((bool(state.history and state.history.get("disputed")), state.review_required, state.init_incomplete, state.pending_observations,
                             state.blocked_days, stops, unknown, journal["circuit_breaker_open"])),
        unknown_attempts=unknown, unresolved_attempts=unresolved,
    )


def _close_evidence(d: PilotDeployment, h) -> dict:
    """Describe the last settled close. Missing evidence must not hide the risk fields."""
    try:
        saved, _ = load(d.namespace.baseline_state)
        text, _ = GcsPilotCapStateStore(d.namespace.signal_state).load()
        assert saved is not None and text is not None
        signal = strict_json_loads(text)
        require(saved.registration_sha256 == signal["registration_sha256"] == d.registration_sha256)
        baseline = saved.baseline
        require(baseline.trade_date > baseline.pilot_start)
        level = "lower_" if h["step"] == 2 else ""
        book = signal.get("book") or {}  # Unset between a month's first close and its rebalance.
        drawdown = max(Decimal(0), 1 - Decimal(h["index"]) / Decimal(h[level + "peak"]))
        return dict(date=baseline.flex_through.isoformat(), drawdown=round(float(drawdown), 6),
                    dd_eff_current=float(h[level + "budget"]), book=book.get("choice"))
    except Exception:
        return {}


def _schedule(d, state, fields):
    h = state.history
    notices = h.get("notices", {})
    expiry = fields["valid_until"]["value"]
    level = "NORMAL"
    if notices.get("warning", {}).get("active"):
        level = "L2"
    if notices.get("severe", {}).get("active"):
        level = "L3"
    if state.max_loss_latched_at or state.daily_latched_at or not expiry or datetime.fromisoformat(expiry) <= _utc_now():
        level = "L4"
    keys = ("step", "floor", "ended", "breach", "trend_ended", "notices")
    return {"schedule": dict({k: h[k] for k in keys if k in h}, level=level, **_close_evidence(d, h),
                             disputed_samples=len(h.get("disputed", ())))}


def _read_risk(fields, d: PilotDeployment, root: str):
    state = journal = None

    def guard():
        nonlocal state
        state, generation = _guard(d, root)
        return dict(pending_reservations=len(state.pending), guard_generation=generation)

    def ledger():
        nonlocal journal
        _, read = order_readers(d, None, _utc_now)
        journal = read()
        return dict(journal_head=journal["head_sha256"])

    _sample(fields, ("pending_reservations", "guard_generation"), "PILOT_STATE_UNAVAILABLE", guard)
    _sample(fields, ("journal_head",), "PILOT_JOURNAL_UNAVAILABLE", ledger)
    names = ("daily_locked", "cumulative_locked", "review_required", "unknown_attempts", "unresolved_attempts")
    _sample(fields, names, "PILOT_RISK_UNAVAILABLE", lambda: _risk(state, journal) if state and journal else {},
            sampled_at=fields["pending_reservations"]["sampled_at"])
    if state and getattr(state, "history", None):
        _sample(fields, ("schedule",), "PILOT_RISK_UNAVAILABLE", lambda: _schedule(d, state, fields))
    if fields["review_required"]["value"] is False and fields["unresolved_attempts"]["value"] == 0:
        return state
    return None


def _lease(d: PilotDeployment, root: str) -> dict:
    text, generation = GcsPilotCapStateStore(d.lease_state).load()
    if text is None:
        return {"lease": {"state": "free"}}
    record = strict_json_loads(text)
    _validate_record(record, root)
    if record["state"] == "held":
        return {"lease": {"state": "held", "holder_generation": generation}}
    return {"lease": {"state": "free"}}


def _stop(d: PilotDeployment) -> dict:
    text, generation = GcsPilotCapStateStore(d.namespace.stop_object).load()
    if text is None:
        raise ValueError
    revision, enabled = _permit(text, d.mode)
    return {"stop": dict(enabled=enabled, stop_revision=revision, generation=generation)}


def _expiry(d: PilotDeployment) -> dict:
    cap = parse_pilot_cap_record(PilotWiring(d, read_gcs_object).read_document("pilot-live-cap.v1"))
    if cap.binding != d.binding:
        raise ValueError
    return {"valid_until": cap.valid_until.isoformat()}


def _latest_day(d: PilotDeployment) -> tuple[str, list]:
    # A UUID has no time ordering. Compare received_at across all calls on the latest ET day.
    client = storage.Client()
    day, candidates = "", []
    for source in ("receipts", "observe_reports", "registration_candidates"):
        prefix = getattr(d, source)
        if not prefix:
            continue
        bucket, _, path = prefix.removeprefix("gs://").partition("/")
        for blob in client.list_blobs(bucket, prefix=path + "calls/"):
            key = blob.name.removeprefix(path)
            match = re.fullmatch(r"calls/([0-9]{4}-[0-9]{2}-[0-9]{2})/([0-9a-f]{32})[.]json", key)
            if not match:
                raise ValueError
            if match[1] > day:
                day, candidates = match[1], []
            if match[1] == day:
                candidates.append((blob, source, key, match[2]))
    return day, candidates


def _latest_call(d: PilotDeployment) -> dict:
    day, candidates = _latest_day(d)
    latest = None
    result = {}
    for blob, source, key, call_id in candidates:
        receipt = strict_json_loads(blob.download_as_bytes().decode("utf-8"))
        received = datetime.fromisoformat(receipt["received_at"])
        if (receipt["schema_version"] != "pilot-call-receipt.v1" or receipt["call_id"] != call_id
                or receipt["service"] != d.service_name or received.utcoffset() is None
                or received.astimezone(_ET).date().isoformat() != day):
            raise ValueError
        if latest is None or received > latest:
            latest = received
            result["latest_call"] = dict(prefix=source, key=key, received_at=received.isoformat())
    return result


def read_status(main, d: PilotDeployment) -> dict:
    fields: dict = {}
    root = "v1/" + submission_binding_digest({"broker": "ibkr", "account_id": d.namespace.account_id})
    _sample(fields, ("valid_until",), "APPROVAL_UNAVAILABLE", lambda: _expiry(d))
    state = _read_risk(fields, d, root)
    expiry = fields["valid_until"]["value"]
    if not expiry or (datetime.fromisoformat(expiry) <= _utc_now() and not getattr(state, "history", None)):
        state = None
    _read_book(fields, main, d, state)
    _sample(fields, ("lease",), "LEASE_UNAVAILABLE", lambda: _lease(d, root))
    _sample(fields, ("stop",), "STOP_UNAVAILABLE", lambda: _stop(d))
    _sample(fields, ("approval_digests",), "PINS_UNAVAILABLE", lambda: {"approval_digests": dict(d.document_digests)})
    _sample(fields, ("latest_call",), "CALL_RECEIPT_UNAVAILABLE", lambda: _latest_call(d))
    return fields
