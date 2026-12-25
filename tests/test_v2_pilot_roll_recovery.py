"""Synthetic loss, readback and overnight execution boundaries with the real cap guard."""

from dataclasses import replace
from datetime import datetime, time, timedelta
from decimal import Decimal
import json
from unittest.mock import Mock, patch

import pytest
from ib_insync import Position, Stock
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard, _parse

from interactive_brokers_platform.application.v2_pilot_baseline import REVIEW, load
from interactive_brokers_platform.application.v2_pilot_coverage import TradeConfirmations
from interactive_brokers_platform.application.v2_pilot_facts import _ET
from interactive_brokers_platform.application.v2_pilot_registration import capture, register
from tests import pilot_live_support as support
from tests.test_v2_pilot_config import NOW
from tests.test_v2_pilot_day_roll import DAY, _assert_lease_refuses, _harness, _next, _pilot, _report, _saved, _timeout
from tests.test_v2_pilot_facts import fill
from tests.test_v2_pilot_registration import _cap, _incomplete, approve
from tests.test_v2_pre_submit_guard import _clear_marker, _healthy_observations


def _registered(monkeypatch, max_loss="10"):
    p = _harness(monkeypatch, max_loss=max_loss)
    p.ib.positions = [Position(p.ns.account_id, Stock("QLD", "SMART", "USD"), 5, 50)]
    for tag in ("TotalCashValue", "SettledCash"):
        p.ib.values[tag].value = "750"
    approve(p)
    assert register(p.runtime).status == "completed"
    weights = {"QLD": Decimal("0.3")}
    p.plan = replace(p.plan, frozen_targets=weights, targets=weights)
    return p


def _run(p, closes, ask: float = 50, seconds=0):
    now = NOW + timedelta(days=len(closes), seconds=seconds)
    _next(p, _report(p, shares=5, cash="750", closes=closes), now)
    p.quote = replace(p.quote, bid=ask - .01, ask=ask, trade_price=ask, event_time=now, trade_time=now)
    p.heartbeats = _healthy_observations(now)
    p.halt = _clear_marker(now)
    pnl = (Decimal(str(ask)) - 50) * 5
    p.ib.values["NetLiquidation"].value = str(1000 + pnl)
    p.ib.values["UnrealizedPnL"].value = str(pnl)
    p.plan = replace(p.plan, orders=(replace(p.order, quantity=1, limit_price=ask),))
    return support.run_pilot_live(signal_date=now.date() - timedelta(days=1), runtime=p.runtime)


def test_roll_latches_intraday_loss_before_rebound(monkeypatch):
    p = _registered(monkeypatch)
    with patch.object(PilotReservationGuard, "_missed", autospec=True, side_effect=PilotReservationGuard._missed) as stop:
        assert _run(p, [1000], 48).status == "completed"
        assert [c.args[1] for c in stop.call_args_list] == [{"PILOT_RECONCILIATION_REQUIRED"}]
    state = _parse(_cap(p)[0])
    assert state.daily_latched_at and state.max_loss_latched_at and not p.ib.writes
    assert _run(p, [1000], 50, 30).status == "blocked"
    state = _parse(_cap(p)[0])
    assert state.daily_latched_at and state.max_loss_latched_at and not p.ib.writes


@pytest.mark.parametrize("closes", [[990], [990, 1000], [1004, 990, 1000], [1001, 999, 1002]])
def test_recover_checks_each_flex_close_before_advancing(monkeypatch, closes):
    p = _registered(monkeypatch)
    recover, steps = PilotReservationGuard.recover, []

    def trace(guard, *, facts, recovery):
        assert recovery.previous_watermark == guard.read_state().watermark < recovery.day_opened_at
        assert facts.loss.nav_usd == recovery.previous_close_nav_usd
        steps.append((recovery.day_opened_on, recovery.previous_close_nav_usd))
        return recover(guard, facts=facts, recovery=recovery)

    monkeypatch.setattr(PilotReservationGuard, "recover", trace)
    first = _run(p, closes)
    assert not p.ib.writes
    if 990 in closes:
        assert first.reasons == (REVIEW,)
        later = [990, 1000] if len(closes) == 1 else closes
        _assert_lease_refuses(p, lambda: _run(p, later, seconds=30))
        state = _parse(_cap(p)[0])
        # The cumulative lock stays. The daily lock belonged to the session that ended.
        assert state.max_loss_latched_at and not state.daily_latched_at and not p.ib.writes
        closes = closes[:closes.index(990) + 1]
    else:
        retry = _run(p, closes, seconds=30)
        assert first.status == retry.status == "completed", retry.reasons
        assert _saved(p)[1] == 7 and len(p.ib.writes) == 1
    assert steps == [(DAY + timedelta(days=i), nav) for i, nav in enumerate(closes, 1)]


@pytest.mark.parametrize("closes,ask", [([994], 48.8), ([994, 988], 47.6), ([997, 991], 48.4)])
def test_close_below_the_daily_limit_rolls_without_the_owner(monkeypatch, closes, ask):
    """Daily limit 5, cumulative limit lifted. A falling session must not lock the next one."""
    p = _registered(monkeypatch, max_loss="100")
    first = _run(p, closes, ask)
    assert first.status == "completed", first.reasons
    state = _parse(_cap(p)[0])
    assert state.trade_date == DAY + timedelta(days=len(closes)) and state.day_start_nav_usd == closes[-1]
    assert not state.daily_latched_at and not state.max_loss_latched_at and not state.review_required
    assert json.loads(p.objects[p.runtime.lease_state])["state"] == "released"
    # A further fall on the new day still locks that day, and a rebound does not clear it.
    _run(p, closes, ask - 1.2, seconds=30)
    assert _parse(_cap(p)[0]).daily_latched_at
    assert _run(p, closes, ask, seconds=60).status == "blocked"
    assert _parse(_cap(p)[0]).daily_latched_at and not p.ib.writes


@pytest.mark.parametrize("point", ["stage", "cap"])
def test_readback_failure_keeps_lease_across_sessions(monkeypatch, point):
    p = _registered(monkeypatch)
    with monkeypatch.context() as patch:
        failed = _timeout(patch, p, point)
        assert _run(p, [1000]).reasons == (REVIEW,)
        assert failed and _saved(p)[1] == 2
    before = _saved(p), _cap(p)
    _assert_lease_refuses(p, lambda: _run(p, [1000, 1001]))
    assert (_saved(p), _cap(p)) == before
    saved, version = _saved(p)
    assert version == 2 and saved.staged and saved.staged.candidate.day_start_nav_usd == 1000
    assert _parse(_cap(p)[0]).trade_date == DAY + timedelta(days=int(point == "cap"))
    assert not p.ib.writes


def _overnight(p, round_trip):
    midnight = datetime.combine(p.ib.now.astimezone(_ET).date(), time.min, _ET)
    rows = [fill("evening-buy", fee=0.5)]
    if round_trip:
        rows.append(fill("evening-sell", price=51, side="SLD", fee=0.5))
    for index, row in enumerate(rows):
        row.execution.acctNumber = p.ns.account_id
        row.execution.time = midnight - timedelta(hours=3 - index)
        row.execution.orderId = row.execution.clientId = 0
    p.ib.executions = rows


@pytest.mark.parametrize("wired", [False, True])
def test_midnight_response_cannot_hide_registration_trade(monkeypatch, wired):
    p = support.Harness(monkeypatch)
    p.ib.positions = [Position(p.ns.account_id, Stock("QLD", "SMART", "USD"), 1, 50.5)]
    for tag in ("TotalCashValue", "SettledCash"):
        p.ib.values[tag].value = "950"
    p.ib.values["UnrealizedPnL"].value = "-0.50"
    approve(p)
    _overnight(p, False)
    if not wired:
        p.runtime = replace(p.runtime, read_trade_confirmations=None)
    with pytest.raises(ValueError, match=REVIEW):
        capture(p.runtime, support.initial_signal())
    assert register(p.runtime).reasons == (REVIEW,)
    assert load(p.ns.baseline_state) == _cap(p) == (None, 0)


@pytest.mark.parametrize("gap", ["missing", "reported", "partial", "other-account", "continuous"])
def test_midnight_response_cannot_hide_flat_round_trip(monkeypatch, gap):
    p = _pilot(monkeypatch)
    _next(p)
    _overnight(p, True)
    if gap in ("missing", "continuous"):
        p.runtime = replace(p.runtime, read_trade_confirmations=None)
    if gap == "continuous":
        p.ib.reports = p.ib.executions
        p.runtime = replace(p.runtime, gateway_connected_since=lambda: NOW)
    if gap in ("partial", "other-account"):
        def incomplete(start, end):
            assert start.astimezone(_ET).hour == 16 and end.astimezone(_ET).hour == 0
            if gap == "partial":
                return TradeConfirmations(p.ns.account_id, start + timedelta(seconds=1), end, ())
            return TradeConfirmations("other", start, end, ())
        p.runtime = replace(p.runtime, read_trade_confirmations=incomplete)
    assert p.run().reasons == (REVIEW,)
    assert _saved(p)[1] == 1 and not p.ib.writes


def test_continuous_gateway_covers_gap_without_confirmations(monkeypatch):
    p = _pilot(monkeypatch)
    _next(p)
    p.runtime = replace(p.runtime, read_trade_confirmations=None, gateway_connected_since=lambda: NOW)
    assert p.run().status == "completed" and _saved(p)[1] == 3


CREATE = ["baseline", "initial_signal", "initialized", "initial_cap"]
RESUME = ["continue_init", "observation_marker", "clear_evidence"]
ROLL = ["stage", "gap", "marker", "recover", "current_marker", "current_result", "signal", "publish"]


@pytest.mark.parametrize("point", CREATE + RESUME + ROLL)
@pytest.mark.parametrize("failure", ["pending", "replayed", "unknown"])
def test_unconfirmed_cas_keeps_the_original_holder(monkeypatch, point, failure):
    sequence, setup = next((names, build) for names, build in (
        (CREATE, _harness), (RESUME, _incomplete), (ROLL, _registered)) if point in names)
    p, points = setup(monkeypatch), iter(sequence)
    if point in CREATE:
        approve(p)
    cas, pending = GcsPilotCapStateStore.compare_and_set, []

    def interrupt(store, document, version):
        if next(points) != point:
            return cas(store, document, version)
        pending.append((store, document, version))
        if failure == "pending":
            raise TimeoutError
        assert cas(store, document, version)
        return cas(store, document, version) if failure == "replayed" else None

    monkeypatch.setattr(GcsPilotCapStateStore, "compare_and_set", interrupt)
    result = _run(p, [1000]) if point in ROLL else register(p.runtime)
    held = p.objects[p.runtime.lease_state]
    assert result.reasons == (REVIEW,) and json.loads(held)["state"] == "held"
    assert _run(p, [1000], 48, 30).reasons == ("PILOT_RUN_LEASE_UNAVAILABLE",)
    [request] = pending
    if failure == "pending":
        assert cas(*request)
        if point == "publish":
            assert _saved(p)[1] == 3
    assert p.objects[p.runtime.lease_state] == held and not p.ib.writes


def test_uncertain_fallback_journal_create_keeps_lease(monkeypatch):
    p = _registered(monkeypatch)
    monkeypatch.setattr(PilotReservationGuard, "_save", Mock(return_value=False))
    monkeypatch.setattr(p.objects, "create_text", create := Mock(side_effect=ConnectionError))
    assert _run(p, [1000]).reasons == (REVIEW,)
    create.assert_called_once()
    assert json.loads(p.objects[p.runtime.lease_state])["state"] == "held"
