"""Native order identity joins against actual QPK journal and synthetic IB receipts."""

from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from quant_platform_kit.common.execution_state import ExecutionMarkerStore

from interactive_brokers_platform.application.v2_pilot_live_factory import build_pilot_cycle
from interactive_brokers_platform.application.v2_pilot_order_keys import _Link, _index, order_key_reader
from interactive_brokers_platform.application.v2_pilot_wiring_config import PREFIX, load_deployment
from tests.pilot_live_support import Harness
from tests.pilot_outcome_support import _broker_book, _partial_ack, _terminal_book, _unknown_submission
from tests.test_v2_pilot_facts import fill
from tests.test_v2_pilot_wiring import B, live_env


@pytest.fixture
def live(monkeypatch):
    p = Harness(monkeypatch, smoke_complete=True)
    raw = live_env()
    for name in ("APPROVAL_PREFIX", "FUSE_URI", "HALT_MARKER_URI", "STOP_OBJECT"):
        raw[PREFIX + name] = raw[PREFIX + name].replace(B + "live/", B + "protected/")
    raw.update({PREFIX + k: v for k, v in dict(
        ACCOUNT_ID=p.ns.account_id, EXECUTION_MARKER=p.ns.execution_marker, LEASE_STATE=p.runtime.lease_state,
        CAPITAL_STATE=p.ns.capital_state, BASELINE_STATE=p.ns.baseline_state, SIGNAL_STATE=p.ns.signal_state,
    ).items()})
    read = order_key_reader(load_deployment(raw), p.ib, p.runtime.now)
    p.runtime = replace(p.runtime, read_order_keys=read)
    p.initialize()
    return p


def _accepted(live):
    original = live.ib.placeOrder

    def placed(*args):
        trade = original(*args)
        order = trade.order
        order.permId = 21
        trade.orderStatus = SimpleNamespace(status="Submitted", filled=0, permId=21, orderId=7, clientId=1)
        return trade

    live.ib.placeOrder = placed
    assert live.run().status == "completed"
    return live.risk.read_state().pending[0]


def _change(live, suffix, **changes):
    uri, = [k for k in live.objects if k.endswith(f"/{suffix}.json")]
    data = json.loads(live.objects[uri])
    data["metadata"].update(changes)
    live.objects[uri] = json.dumps(data)


def test_fresh_scan_repeated_receipt_and_released_order(live):
    read = live.runtime.read_order_keys
    assert read() == {}
    item = _accepted(live)
    expected = {(21, 1, 7): item.order.order_key}
    assert read() == expected
    _broker_book(live, 2)
    live.runtime = replace(live.runtime, read_order_keys=read)
    assert live.run().status == "completed"
    assert not live.risk.read_state().pending and read() == expected
    assert live.run().status == "completed" and len(live.ib.writes) == 1
    _change(live, "permanent", permanent_id=22)
    with pytest.raises(ValueError):
        read()
    assert not build_pilot_cycle(live.runtime).snapshot().risk.exposure.reconciled
    assert live.run().status == "blocked" and len(live.ib.writes) == 1


@pytest.mark.parametrize("initial", ["fill-0", "other"])
def test_ack_is_subset_of_later_fills(live, initial):
    read = live.runtime.read_order_keys
    _partial_ack(live, initial)
    assert live.run().status == "completed"
    item, = live.risk.read_state().pending
    assert read() == {}
    _broker_book(live, 2, prices=[49.9, 50])
    live.runtime = replace(live.runtime, read_order_keys=read)
    assert read() == {(21, 1, 7): item.order.order_key}
    receipt = live.run()
    assert (receipt.status == "completed") == (initial == "fill-0"), receipt.reasons
    assert bool(live.risk.read_state().pending) == (initial != "fill-0")


@pytest.mark.parametrize("quantity", [0, 2])
def test_missing_identity_needs_broker_reference_to_settle_unknown(live, quantity):
    read = live.runtime.read_order_keys
    item = _unknown_submission(live, "timeout")
    assert read() == {}
    completed, _ = _terminal_book(live, item, quantity)
    live.runtime = replace(live.runtime, read_order_keys=read)
    completed.order.orderRef = ""
    for row in live.ib.executions:
        row.execution.orderRef = ""
    assert read() == {}
    assert live.run().status == "blocked" and live.risk.read_state().pending == (item,)
    completed.order.orderRef = item.attempt_id
    for row in live.ib.executions:
        row.execution.orderRef = item.attempt_id
    assert read() == {(21, 1, 7): item.order.order_key}
    assert len(live.ib.writes) == 1


@pytest.mark.parametrize("quantity", [0, 2])
def test_independent_terminal_after_timeout(live, quantity):
    read = live.runtime.read_order_keys
    item = _unknown_submission(live, "timeout")
    _terminal_book(live, item, quantity)
    live.runtime = replace(live.runtime, read_order_keys=read)
    assert read() == {(21, 1, 7): item.order.order_key}
    assert live.run().status == "completed"
    assert not live.risk.read_state().pending and len(live.ib.writes) == 1


@pytest.mark.parametrize("fault", ["account", "client", "number", "permanent"])
def test_broker_supplement_conflict_keeps_reservation(live, fault):
    read = live.runtime.read_order_keys
    item = _unknown_submission(live, "timeout")
    completed, _ = _terminal_book(live, item)
    live.runtime = replace(live.runtime, read_order_keys=read)
    if fault == "account":
        completed.order.account = "foreign"
    elif fault == "permanent":
        completed.order.permId += 1
    elif fault == "number":
        live.ib.executions[0].execution.orderId += 1
    else:
        live.ib.executions[0].execution.clientId += 1
    with pytest.raises(ValueError):
        read()
    assert live.run().status == "blocked" and live.risk.read_state().pending == (item,)


@pytest.mark.parametrize("suffix,changes", [
    ("broker", dict(order_id="8")), ("broker", dict(order_id="07")), ("permanent", dict(permanent_id=True)),
    ("pending", dict(client_id=2)), ("pending", dict(source_run_id="other")), ("pending", dict(strategy="other")),
    ("pending", dict(quantity=1)), ("pending", dict(attempt_id="other")), ("pilot_ack", dict(account="foreign")),
    ("pilot_ack", dict(order_ref="other")), ("pilot_ack", dict(identities=[])),
    ("pilot_ack", dict(identities=[[21, 1, 7, ""], [22, 1, 7, ""]])),
    ("pilot_ack", dict(identities=[[21, 1, 7, ""], [21, 1, 7, "other"]])),
    ("pilot_ack", dict(execution_ids=["x", "x"])),
])
def test_bad_receipt_blocks_even_an_empty_broker_book(live, suffix, changes):
    item = _accepted(live)
    _change(live, suffix, **changes)
    with pytest.raises((ValueError, RuntimeError)):
        live.runtime.read_order_keys()
    assert not build_pilot_cycle(live.runtime).snapshot().risk.exposure.reconciled
    assert live.run().status == "blocked" and live.risk.read_state().pending == (item,)


@pytest.mark.parametrize("identity", [(21, 1, 7), (21, 2, 8), (22, 1, 7)])
def test_cross_attempt_identity_collision(identity):
    perm, client, number = identity
    with pytest.raises(ValueError):
        _index([_Link("a", "first", 1, 21, 7), _Link("b", "next", client, perm, number)])


@pytest.mark.parametrize("fault", ["truncated", "unconfirmed", "over-limit", "duplicate", "wrong_path", "missing"])
def test_bounded_enumeration(live, monkeypatch, fault):
    item = _accepted(live)
    scan = ExecutionMarkerStore._recent_ledger_entries

    def altered(store, **options):
        assert options["record_limit"] == 10000
        entries = scan(store, **options)
        if fault == "truncated":
            options["truncation_out"].append(True)
        if fault == "unconfirmed":
            options["truncation_out"].clear()
        if fault == "over-limit":
            return [entries[0]] * 10001
        if fault == "duplicate":
            return entries * 2
        if fault == "wrong_path":
            return [("foreign", entries[0][1]), *entries[1:]]
        return [] if fault == "missing" else entries

    monkeypatch.setattr(ExecutionMarkerStore, "_recent_ledger_entries", altered)
    with pytest.raises((ValueError, RuntimeError)):
        live.runtime.read_order_keys()
    assert live.run().status == "blocked" and live.risk.read_state().pending == (item,)


def test_pre_place_refresh_refuses_read_error(live):
    read = Mock(side_effect=[{}, TimeoutError()])
    live.runtime = replace(live.runtime, read_order_keys=read)
    assert live.run().status == "blocked"
    assert not live.ib.writes and read.call_count == 2


def test_unreferenced_cached_fill_does_not_complete_a_timeout(live):
    _unknown_submission(live, "timeout")
    live.ib.reports = [fill()]
    assert live.runtime.read_order_keys() == {}


def test_pre_place_refusal_has_no_broker_identity(live):
    live.ib.on_qualify = lambda: live.control.update(halted=True)
    assert live.run().status == "blocked" and not live.ib.writes
    assert any(name.endswith("/not_submitted.json") for name in live.objects)
    assert live.runtime.read_order_keys() == {}
    _change(live, "not_submitted", reason="")
    with pytest.raises(RuntimeError):
        live.runtime.read_order_keys()


def test_ack_alone_identifies_native_order_after_receipt_interruption(live):
    item = _accepted(live)
    for suffix in ("broker", "permanent"):
        uri, = [key for key in live.objects if key.endswith(f"/{suffix}.json")]
        del live.objects[uri]
    assert live.runtime.read_order_keys() == {(21, 1, 7): item.order.order_key}


def test_open_order_echo_recovers_missing_permanent_identity(live):
    assert live.run().status == "completed"
    item, = live.risk.read_state().pending
    read = live.runtime.read_order_keys
    assert read() == {}
    _broker_book(live, 0)
    assert read() == {(21, 1, 7): item.order.order_key}
    live.ib.active[0].order.orderRef = "foreign"
    assert read() == {}


def test_supplement_read_failure_restores_gateway_error_mode(live):
    item = _unknown_submission(live, "timeout")
    live.ib.reqCompletedOrders = Mock(side_effect=TimeoutError())
    with pytest.raises(TimeoutError):
        live.runtime.read_order_keys()
    assert not live.ib.RaiseRequestErrors
    assert live.run().status == "blocked" and live.risk.read_state().pending == (item,)
