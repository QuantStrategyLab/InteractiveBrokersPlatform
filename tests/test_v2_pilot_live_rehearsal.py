"""Pilot rehearsal (PAPER) integration tests on the shared synthetic harness."""

from dataclasses import replace

import pytest
from quant_platform_kit.common.session_guarded_execution_port import (
    SessionGuardRejected,
)

from interactive_brokers_platform.application.v2_pilot_live_factory import (
    build_pilot_cycle,
)
from interactive_brokers_platform.entrypoints.v2_pilot_live import run_pilot_live
from interactive_brokers_platform.entrypoints.v2_pilot_rehearsal import (
    run_pilot_rehearsal,
)
from tests.pilot_live_support import Harness
from tests.test_v2_pilot_config import ACCOUNT, LIMITS
from tests.test_v2_pilot_facts import DAY
from tests.test_v2_pilot_rehearsal import (
    PAPER_GUARD_MISMATCHES,
    PAPER_IDENTITY_MISMATCHES,
)


@pytest.mark.parametrize("paused", [False, True])
def test_rehearsal_builds_same_chain_with_paper_permission(monkeypatch, paused):
    paper = Harness(monkeypatch, paper=True)
    paper.initialize()
    with pytest.raises(ValueError, match="PILOT_LIVE_REQUIRED"):
        run_pilot_live(signal_date=DAY, runtime=paper.runtime)
    if paused:
        paper.ib.on_qualify = lambda: paper.control.update(stop_revision=2)
    receipt = run_pilot_rehearsal(signal_date=DAY, runtime=paper.runtime)
    assert paper.ib.qualified == 1 and paper.reads == 0
    assert receipt.status == ("blocked" if paused else "completed"), receipt.reasons
    assert len(paper.ib.writes) == (0 if paused else 1)
    if not paused:
        assert paper.ib.writes[0][1].account == ACCOUNT


@pytest.mark.parametrize("changes", PAPER_GUARD_MISMATCHES)
def test_rehearsal_rejects_guard_mismatch(monkeypatch, changes):
    paper = Harness(monkeypatch, paper=True)
    paper.initialize()
    runtime = replace(paper.runtime, guard=replace(paper.runtime.guard, **changes))
    receipt = run_pilot_rehearsal(signal_date=DAY, runtime=runtime)
    assert receipt.status == "blocked" and not paper.ib.qualified and not paper.ib.writes


@pytest.mark.parametrize("changes", PAPER_IDENTITY_MISMATCHES)
def test_rehearsal_rejects_identity_mismatch(monkeypatch, changes):
    paper = Harness(monkeypatch, paper=True)
    paper.initialize()
    paper.identity = replace(paper.identity, **changes)
    receipt = run_pilot_rehearsal(signal_date=DAY, runtime=paper.runtime)
    assert receipt.status == "blocked" and not paper.ib.qualified and not paper.ib.writes


@pytest.mark.parametrize("missing", [True, False])
def test_rehearsal_requires_independent_resource_approval(monkeypatch, missing):
    paper = Harness(monkeypatch, paper=True)
    paper.initialize()
    approval = paper.runtime.paper_approval
    assert approval
    changed = replace(approval, namespace=replace(paper.ns, trading_switch="different-switch"))
    runtime = replace(paper.runtime, paper_approval=None if missing else changed)
    with pytest.raises(SessionGuardRejected):
        build_pilot_cycle(runtime)
    receipt = run_pilot_rehearsal(signal_date=DAY, runtime=runtime)
    assert receipt.status == "blocked" and not paper.ib.qualified and not paper.ib.writes


def test_rehearsal_build_error_has_redacted_blocked_receipt(monkeypatch):
    from unittest.mock import Mock

    paper = Harness(monkeypatch, paper=True)
    runtime = replace(paper.runtime, read_identity=Mock(side_effect=OSError(ACCOUNT)))
    receipt = run_pilot_rehearsal(signal_date=DAY, runtime=runtime)
    assert receipt.status == "blocked" and receipt.reasons == ("PILOT_FACTS_INCOMPLETE",)
    assert receipt.approval_id == LIMITS["approval_id"] and ACCOUNT not in repr(receipt)
    assert not paper.ib.writes
