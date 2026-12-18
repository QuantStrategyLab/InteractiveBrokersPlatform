"""Owner recovery of a cumulative loss lock under the existing account lease."""

from datetime import date

from quant_platform_kit.common._account_run_lease import Lease
from quant_platform_kit.common.jsonio import strict_json_loads
from quant_platform_kit.common.pilot_reservations import PilotRecovery
from quant_platform_kit.risk.pilot_live_cap import _parse_state

from .v2_pilot_baseline import initialized, load, matches, require
from .v2_pilot_facts import PilotBaseline, _ET, collect_pilot_facts
from .v2_pilot_live_factory import _PilotCycle, verified_cycle
from .v2_pilot_market import read_pilot_market
from .v2_pilot_rehearsal import PilotCycleReceipt
from .v2_pilot_run_lease import run_with_lease, track_writes
from .v2_pilot_runtime import PilotRuntime
from .v2_pilot_trade_evidence import TradeEvidence
from .v2_pilot_wiring_config import REAUTHORIZATION


def _fresh_facts(cycle: _PilotCycle, baseline: PilotBaseline):
    r = cycle.r
    keys = r.read_order_keys()
    report = r.read_flex()
    with r.open_quotes(cycle.limits) as read:
        market = read_pilot_market(r.ib, limits=cycle.limits, read_quote=read, utc_now=r.now,
                                   monotonic=r.monotonic, checks=cycle.trade.checks)
        require(market.reason is None)
        snapshot = collect_pilot_facts(
            ib=r.ib, config=cycle.config, baseline=baseline, now=r.now(), flex_report=report,
            quotes=market.quotes, order_keys=keys,
        )
        require(not snapshot.unreported and market.recheck is not None and market.recheck(r.now()) is None)
        return snapshot.risk


def _recover(cycle: _PilotCycle) -> tuple[str, ...]:
    r, limits = cycle.r, cycle.limits
    cap = limits.cap_record
    evidence = strict_json_loads(r.read_document(REAUTHORIZATION))
    require(evidence == dict(
        schema_version=REAUTHORIZATION, approval_id=limits.approval_id,
        cap_record_digest=cap.digest, max_loss_reapproval=limits.max_loss_reapproval,
    ))
    saved, _ = load(r.namespace.baseline_state)
    if saved is None or saved.registration_sha256 != r.registration_sha256:
        raise ValueError("PILOT_BASELINE_MISSING")
    require(saved.staged is None and saved.max_observation_gap == r.max_observation_gap)
    require(saved.baseline.trade_date == cycle.day and initialized(r.namespace.capital_state))
    guard = cycle._guard(saved.registration_sha256)
    state = guard.read_state()
    require(matches(saved.baseline, state) and state.max_loss_latched_at is not None)
    require(cap.replaces == _parse_state(state.guard).digest)
    proof = PilotRecovery(
        evidence["approval_id"], state.trade_date, state.watermark,
        max_loss_reapproval=evidence["max_loss_reapproval"],
        predecessor_json=r.read_document(f"pilot-live-cap.v1.{cap.replaces}.json"),
    )
    facts = _fresh_facts(cycle, saved.baseline)
    track_writes()
    result = guard.recover(facts=facts, recovery=proof)
    require(guard._approved(result.state) and result.state.max_loss_latched_at is None)
    return result.reasons


def reauthorize(runtime: PilotRuntime, *, call_id: str) -> PilotCycleReceipt:
    day: date = runtime.now().astimezone(_ET).date()
    trade = TradeEvidence.start(runtime, call_id)

    def invoke(lease: Lease) -> PilotCycleReceipt:
        try:
            cycle = verified_cycle(runtime, lease, registration=True, capture_only=True, trade=trade)
            remaining = _recover(cycle)
        except Exception:
            reasons = ("PILOT_REAUTHORIZATION_FAILED",)
            return PilotCycleReceipt("blocked", reasons, trade.evidence(reasons, interrupted=True), day,
                                     runtime.approval_id, "", runtime.risk_tier, "", None)
        return PilotCycleReceipt("completed", remaining, trade.evidence(remaining), day, runtime.approval_id,
                                 cycle.limits.strategy_version, runtime.risk_tier, cycle.limits.calendar_version, None)

    return run_with_lease(runtime, day, "reauthorize", invoke, trade)
