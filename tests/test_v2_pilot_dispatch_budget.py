"""Instrument the authorizing capture, both binding checks and the pre-place I/O boundary."""

import builtins
from collections import Counter
from dataclasses import replace
import io
import socket

import pytest
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard

from interactive_brokers_platform.application.v2_pilot_live_factory import _PilotCycle
from interactive_brokers_platform.application.v2_pilot_run_lease import PilotStore
from tests.test_v2_pilot_per_call import _call, _fill_buy, _three_symbols


def _instrument(monkeypatch, pilot):
    log = []

    def wrap(obj, method, name, *, after=False):
        original = getattr(obj, method)

        def call(*args, **kwargs):
            if not after:
                log.append(name)
            result = original(*args, **kwargs)
            if after:
                log.append(name)
            return result

        monkeypatch.setattr(obj, method, call)

    for method in ("read_text_versioned", "write_text_if_version", "list", "exists", "read_text", "create_text"):
        wrap(pilot.objects, method, "objects")
    wrap(PilotStore, "load", "state")
    wrap(GcsPilotCapStateStore, "compare_and_set", "state")
    for method in ("reqCurrentTime", "qualifyContracts", "reqPositions", "reqExecutions", "reqAccountUpdates",
                   "reqAllOpenOrders", "reqCompletedOrders", "placeOrder"):
        wrap(pilot.ib, method, "place" if method == "placeOrder" else "broker")
    wrap(_PilotCycle, "_recapture", "capture", after=True)
    wrap(PilotReservationGuard, "require_bound", "bound", after=True)
    wrap(_PilotCycle, "control", "permit", after=True)
    wrap(builtins, "open", "file")
    wrap(io, "open", "file")
    wrap(socket.socket, "connect", "network")
    wrap(pilot.runtime.fuse, "gcs_reader", "fuse")
    ports = {}

    def counted(reader, name):
        def read(*args, **kwargs):
            log.append(name)
            return reader(*args, **kwargs)
        return read

    for name in ("read_halt", "read_document", "read_identity", "read_heartbeats", "read_flex"):
        ports[name] = counted(getattr(pilot.runtime, name), name)
    pilot.runtime = replace(pilot.runtime, **ports)
    return log


def _budget(log):
    start, end = log.index("capture") + 1, log.index("place")
    first = log.index("bound")
    assert log[start:end].count("bound") == 2 and log[end - 1] == "permit"
    # Count adapter calls through the first successful binding, then through the broker write.
    def counts(span):
        return Counter(x for x in span if x != "bound")

    return counts(log[start:first]), counts(log[start:end + 1])


@pytest.mark.parametrize("paper", [True, False])
def test_capture_to_write_budget_independent_of_prior_fills(monkeypatch, paper):
    pilot = _three_symbols(monkeypatch, paper=paper)
    log = _instrument(monkeypatch, pilot)
    budgets = []
    for n in range(4):
        log.clear()
        _call(pilot, 1, smoke=n == 0)
        if n:
            budgets.append(_budget(log))
        _fill_buy(pilot)
    print("PAPER" if paper else "LIVE", [(a.total(), b.total()) for a, b in budgets], budgets[0])
    assert budgets[0] == budgets[1] == budgets[2]
