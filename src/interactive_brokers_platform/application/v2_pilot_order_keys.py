"""Rebuild the account's native identities from the full journal on every read."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import re
from typing import Any

from ib_insync import ExecutionFilter
from quant_platform_kit.common.execution_state import AccountSubmissionSession, submission_binding_digest
from quant_platform_kit.common.jsonio import strict_json_loads

from .broker_reconciliation import _load_recent_executions
from .order_settlement import SettlementStore
from .v2_pilot_facts import OrderKeys, _ET
from .v2_pilot_order_evidence import _identity
from .v2_pilot_run_lease import PilotJournalStore
from .v2_pilot_wiring_config import PilotDeployment


class PilotAttemptUnresolved(Exception):
    """Status cannot attribute a possible submission without an ACK or observation."""


def _check(valid: bool) -> None:
    if not valid:
        raise ValueError("PILOT_ORDER_IDENTITY_CONFLICT")


class _ReceiptMarkers(PilotJournalStore):
    """Check the bounded scan before SettlementStore folds suffixes into a dictionary."""

    def _recent_ledger_entries(self, **options):
        entries = super()._recent_ledger_entries(**options)
        if options["truncation_out"] != [False] or len(entries) > options["record_limit"]:
            raise RuntimeError("settlement_scan_incomplete")
        seen = set()
        for uri, raw in entries:
            marker = strict_json_loads(raw)
            key = marker["marker_key"]
            _check(key not in seen and self._cloud_uri(key) == uri)
            seen.add(key)
        return entries


class _Receipts(SettlementStore):
    """Retain the ACK from the same scan instead of reading every order a second time."""

    def _apply_events(self, record, event):
        super()._apply_events(record, event)
        if record["pilot"]:
            record["ack"] = event["pilot_ack"]


@dataclass(repr=False)
class _Link:
    attempt_id: str
    key: str
    client: int
    perm: int = 0
    number: int = 0

    def merge(self, perm: int, client: int, number: int, ref: str) -> None:
        _check(all(type(i) is int and i >= 0 for i in (perm, client, number)))
        _check(ref in ("", self.attempt_id))
        _check(client == self.client or (client, number) == (0, 0))
        _check(not self.perm or perm in (0, self.perm))
        _check(not self.number or number in (0, self.number))
        self.perm = self.perm or perm
        self.number = self.number or number

    def acknowledge(self, ack: dict, account: str) -> None:
        _check(ack["account"] == account and ack["order_ref"] == self.attempt_id)
        ids, identities = ack["execution_ids"], ack["identities"]
        _check(isinstance(ids, list) and all(isinstance(i, str) and i.strip() for i in ids))
        _check(len(set(ids)) == len(ids) and isinstance(identities, list) and len(identities) >= 2)
        # Order, status and individual fills may repeat one identity. Settlement
        # checks ACK execution IDs against cumulative broker fills, never equality.
        for identity in identities:
            _check(isinstance(identity, list) and len(identity) == 4)
            self.merge(*identity)


def _receipts(link: _Link, observed, order, perm) -> None:
    if observed is not None:
        _check(bool(re.fullmatch(f"{link.client}:[1-9][0-9]*", observed)))
        link.number = int(observed.split(":")[1])
    if order is not None:
        _check(bool(re.fullmatch("[1-9][0-9]*", order)))
        link.merge(0, link.client, int(order), "")
    if perm is not None:
        _check(type(perm) is int and perm > 0)
        link.perm = perm


def _link(store: SettlementStore, attempt: dict, record: dict) -> _Link | None:
    aid, client = record["attempt_id"], record["client_id"]
    _check(attempt["attempt_id"] == aid and attempt["owner_id"] == attempt["profile"] == store.profile)
    _check(record["strategy"] == store.profile and record["source_run_id"] == attempt["intent_id"])
    _check(record["quantity"] == attempt["quantity"] and type(client) is int and client >= 0)
    observed = (attempt["observation"] or {}).get("broker_order_id")
    order, perm = record["order_id"], record["permanent_id"]
    if not record["submitted"]:
        _check(not record["pilot"] and observed is None and perm is None and order is None)
        return None
    link = _Link(aid, attempt["intent_id"] + "/" + attempt["order_sha256"], client)
    _receipts(link, observed, order, perm)
    if record["pilot"]:
        ack = record["ack"]
        if not isinstance(ack, dict):
            raise ValueError("PILOT_ACK_UNAVAILABLE")
        link.acknowledge(ack, store.account_id)
    elif attempt["observation"] is None:
        # The pre-place snapshot sees its own PREPARED attempt and pending receipt.
        _check(order is None and perm is None)
        return None
    return link


def _check_skipped_receipt(record: dict, status_day: date) -> None:
    # The pre-place reader skips both confirmed non-submissions and pending receipts without an ACK.
    if record["submitted"] and datetime.fromisoformat(record["submitted_at"]).astimezone(_ET).date() == status_day:
        raise PilotAttemptUnresolved


def _supplement(ib: Any, account: str, links: dict[str, _Link], now: datetime) -> None:
    """Only independent broker responses with an exact orderRef may supply missing IDs."""
    start = datetime.combine(now.astimezone(_ET).date() - timedelta(days=1), time(20), _ET)
    request = ExecutionFilter(acctCode=account, time=start.astimezone(timezone.utc).strftime("%Y%m%d %H:%M:%S UTC"))
    rows = _load_recent_executions(ib, execution_filter=request, require_response=True)
    for fill in rows:
        ex = fill.execution
        if link := links.get(getattr(ex, "orderRef", "")):
            _check(ex.acctNumber == account)
            link.merge(*_identity(ex))
    previous = ib.RaiseRequestErrors
    try:
        ib.RaiseRequestErrors = True
        for trade in (*ib.reqAllOpenOrders(), *ib.reqCompletedOrders(apiOnly=False)):
            if link := links.get(getattr(trade.order, "orderRef", "")):
                _check(trade.order.account == account)
                link.merge(*_identity(trade.order))
                link.merge(*_identity(trade.orderStatus))
    finally:
        ib.RaiseRequestErrors = previous


def _index(links: list[_Link]) -> OrderKeys:
    result = {}
    permanent, scoped, keys = set(), set(), set()
    for link in links:
        _check(link.key not in keys)
        keys.add(link.key)
        if link.perm:
            _check(link.perm not in permanent)
            permanent.add(link.perm)
        if link.number:
            _check((link.client, link.number) not in scoped)
            scoped.add((link.client, link.number))
        if link.perm and link.number:
            result[link.perm, link.client, link.number] = link.key
    return result


def order_readers(
    deployment: PilotDeployment, ib: Any, now: Callable[[], datetime],
    *, status_day: date | None = None,
) -> tuple[Callable[[], OrderKeys], Callable[[], dict[str, Any]]]:
    ns, profile = deployment.namespace, deployment.binding.strategy_id
    markers = _ReceiptMarkers(local_dir=None, cloud_prefix_uri=ns.execution_marker)
    reader_id = submission_binding_digest({"read": "pilot-order-keys", "profile": profile})
    session = AccountSubmissionSession(
        markers, broker="ibkr", account_id=ns.account_id, profile=profile, owner_id=profile,
        intent_id=reader_id, release_id=reader_id, writer_identity=deployment.writer_identity,
    )
    store = _Receipts(markers, account_id=ns.account_id, profile=profile)

    def read_order_keys() -> OrderKeys:
        attempts = session.read_state()["attempts"]
        records = store.records()  # bounded, raises on truncation
        links = []
        seen = set()
        for record in records:
            aid = record["attempt_id"]
            _check(aid in attempts and aid not in seen)
            seen.add(aid)
            if link := _link(store, attempts[aid], record):
                links.append(link)
            elif status_day is not None:
                _check_skipped_receipt(record, status_day)
        for aid in attempts.keys() - seen:
            attempt = attempts[aid]
            _check(attempt["profile"] == profile and not (attempt["observation"] or {}).get("broker_order_id"))
            if status_day is not None and attempt["observation"] is None:
                # Without the pending receipt we cannot establish the submission date.
                raise PilotAttemptUnresolved
        missing = {link.attempt_id: link for link in links if not (link.perm and link.number)}
        if missing:
            _supplement(ib, ns.account_id, missing, now())
        return _index(links)

    def read_journal() -> dict[str, Any]:
        return session.read_state()

    return read_order_keys, read_journal


def order_key_reader(
    deployment: PilotDeployment, ib: Any, now: Callable[[], datetime],
    *, status_day: date | None = None,
) -> Callable[[], OrderKeys]:
    return order_readers(deployment, ib, now, status_day=status_day)[0]
