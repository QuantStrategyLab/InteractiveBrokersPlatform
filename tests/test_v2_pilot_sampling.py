"""The first account-value request separates retryable reads from protected loss observations."""

from dataclasses import replace
from datetime import timedelta
import json

import pytest
from quant_platform_kit.common._pilot_observation_marker import not_submitted

from tests.test_v2_pilot_day_roll import _next, _pilot, _saved
from tests.test_v2_pilot_inputs import _run
from tests.test_v2_pilot_per_call import _call, _claims, _three_symbols
from tests.test_v2_pilot_registration import _cap
from tests.test_v2_pilot_requote import _tick


def _interrupt_positions(p, stage, delay):
    p.ib.RequestTimeout = 10
    positions = p.ib.reqPositions
    reads = []

    def read():
        reads.append(p.ib.now)
        if len(reads) == 2 * stage - 1:
            if delay is None:
                p.ib.now += timedelta(seconds=p.ib.RequestTimeout)
                raise TimeoutError
            p.ib.now += timedelta(seconds=delay)
        return positions()

    return read


@pytest.mark.parametrize("paper", [True, False])
@pytest.mark.parametrize("delay", [9.25, 8.25, None], ids=["expired", "no-room", "timeout"])
def test_roll_refuses_before_nav_and_retries(monkeypatch, paper, delay):
    p = _pilot(monkeypatch, paper)
    _next(p)
    before = _saved(p), _cap(p), p.ib.refreshes
    with monkeypatch.context() as fault:
        fault.setattr(p.ib, "reqPositions", _interrupt_positions(p, 1, delay))
        result = _run(p, paper)
    reason = "PILOT_FACTS_INCOMPLETE" if delay is None else "PILOT_QUOTE_TIME"
    assert result.status == "blocked" and result.reasons == (reason,)
    assert (_saved(p), _cap(p), p.ib.refreshes) == before and not p.ib.writes
    assert json.loads(p.objects[p.runtime.lease_state])["state"] == "released"
    _next(p, start=p.ib.now + timedelta(seconds=300))
    assert _run(p, paper).status == "completed"
    assert _saved(p)[0].baseline.trade_date == p.ib.now.date() and not p.ib.writes


def _pilot_for_order(monkeypatch, paper):
    p = _three_symbols(monkeypatch, paper=paper)
    p.runtime = replace(p.runtime, max_observation_gap=timedelta(seconds=1200))
    p.seed_baseline()
    return p


@pytest.mark.parametrize("paper", [True, False])
@pytest.mark.parametrize("stage", [1, 2, 3], ids=["first", "second", "final"])
@pytest.mark.parametrize("delay", [None, 9.25], ids=["timeout", "expired"])
def test_pre_nav_refusal_releases_lease_and_allows_next_smoke(monkeypatch, paper, stage, delay):
    p = _pilot_for_order(monkeypatch, paper)
    before, refreshes = _cap(p), p.ib.refreshes
    with monkeypatch.context() as fault:
        fault.setattr(p.ib, "reqPositions", _interrupt_positions(p, stage, delay))
        result = _run(p, paper)
    reason = "PILOT_FACTS_INCOMPLETE" if delay is None else "PILOT_QUOTE_TIME"
    assert result.status == "blocked" and result.reasons == (reason,)
    assert p.ib.refreshes - refreshes == stage - 1 and not p.ib.writes
    assert json.loads(p.objects[p.runtime.lease_state])["state"] == "released"
    state = p.risk.read_state()
    assert not state.review_required and not state.last_gap_at and not state.pending
    if stage == 1:
        assert _cap(p) == before
    attempts = p.risk.session.read_state()["attempts"]
    if stage == 3:
        [attempt] = attempts.values()
        assert not_submitted(attempt) and result.evidence.rejected == result.evidence.reserved == 1
    else:
        assert not attempts and not _claims(p) and result.evidence.reserved == 0
    _tick(p, 300)
    _call(p, 1, smoke=True)
    assert len(p.ib.writes) == 1


@pytest.mark.parametrize("paper", [True, False])
@pytest.mark.parametrize("stage", [1, 2, 3], ids=["first", "second", "final"])
def test_interruption_after_nav_records_gap_or_holds_lease(monkeypatch, paper, stage):
    p = _pilot_for_order(monkeypatch, paper)
    refresh, before = p.ib.reqAccountUpdates, p.ib.refreshes

    def interrupt(account):
        refresh(account)
        if p.ib.refreshes == before + stage:
            if stage == 1:
                raise TimeoutError
            raise SystemExit

    with monkeypatch.context() as fault:
        fault.setattr(p.ib, "reqAccountUpdates", interrupt)
        if stage == 1:
            result = _run(p, paper)
            assert result.status == "blocked" and "PILOT_RECONCILIATION_REQUIRED" in result.reasons
        else:
            with pytest.raises(SystemExit):
                _run(p, paper)
    assert p.ib.refreshes == before + stage and not p.ib.writes
    state = p.risk.read_state()
    lease = json.loads(p.objects[p.runtime.lease_state])["state"]
    assert len(state.pending) == int(stage == 3)
    if stage == 1:
        assert lease == "released" and state.review_required and state.last_gap_at
    else:
        assert lease == "held"
        _tick(p, 300)
        assert _run(p, paper).reasons == ("PILOT_RUN_LEASE_UNAVAILABLE",)
        assert not p.ib.writes and p.risk.read_state().pending == state.pending
