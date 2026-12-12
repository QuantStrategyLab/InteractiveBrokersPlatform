"""Owner-only checkpoint repair after manual paper reconciliation. Never submits."""

import argparse
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import os
from zoneinfo import ZoneInfo

import pandas_market_calendars as mcal

from interactive_brokers_platform.application.v2_autonomous_cycle import (
    _probe_scaling_state, _save_scaling_state, _stamp,
)
from interactive_brokers_platform.application.v2_paper_autonomous_route import _daily_risk
from interactive_brokers_platform.application.v2_paper_state_store import (
    GcsV2CycleClaimStore, GcsV2HwmStateStore, V2CycleClaim, V2StateStoreError, compute_intents_digest, _upload,
)


def resolve(states, claims, signal, orders, *, confirmed, now, bootstrap_nav=None):
    if not confirmed:
        raise ValueError("reconciliation confirmation required")
    day = date.fromisoformat(signal)
    today = now().astimezone(ZoneInfo("America/New_York")).date()
    sessions = mcal.get_calendar("NYSE").valid_days(day - timedelta(days=14), today)
    dates = [stamp.date().isoformat() for stamp in sessions]
    if signal not in dates[:-1]:
        raise ValueError("expected a past NYSE signal date")
    previous = dates[dates.index(signal) - 1]
    state, generation = states.load_or_bootstrap(
        frozen_nav_usd=bootstrap_nav, allow_bootstrap=bootstrap_nav is not None,
    )
    scaling, scale_gen, scaled_date, _ = _probe_scaling_state(states, None)
    if generation:
        if state.last_signal_date not in (previous, signal) or scaled_date not in (state.last_signal_date, signal):
            raise ValueError("nonconsecutive checkpoints")
        if state.last_signal_date == previous and claims.load_claim(previous)[0].status == "in_flight":
            raise ValueError("previous cycle unresolved")
    elif claims.has_prior_claim(signal) or scaled_date not in (None, signal):
        raise ValueError("prior history prevents bootstrap")

    stamp = _stamp(now)
    try:
        claim, claim_gen = claims.load_claim(signal)
    except V2StateStoreError as exc:
        if exc.reason_code != "v2_state_not_found" or orders or state.last_signal_date == signal:
            raise
        claim = V2CycleClaim(signal, "in_flight", compute_intents_digest([]), 0, stamp, stamp)
        claim_gen = 0
    if claim.status != "in_flight":
        raise ValueError("terminal claim")
    resolved = replace(claim, status="resolved_by_owner", orders_placed=orders, updated_at=stamp)
    if claim_gen == 0:
        claim_gen = _upload(claims._blob(signal), claim.to_json_bytes(), generation=0, missing="v2_state_not_found")
    # Carry forward reconciled risk values. Never reset a hold, synthesize a fill or replay a signal.
    if scaled_date != signal:
        if scaling is None:
            _, scaling = _daily_risk(state, None, state.equity_usd, "BALANCED_COMPOUNDING", signal, stamp)
        _save_scaling_state(states, scaling, gen=scale_gen, signal_date=signal, updated_at=stamp, scaling_store=None)
    if state.last_signal_date != signal:
        states.save_optimistic(replace(state, last_signal_date=signal, updated_at=stamp), if_generation_match=generation)
    _upload(claims._blob(signal), resolved.to_json_bytes(), generation=claim_gen, missing="v2_state_not_found")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--signal-date", required=True)
    parser.add_argument("--orders-placed", required=True, type=int)
    parser.add_argument("--confirm-reconciled", required=True, action="store_true")
    parser.add_argument("--bootstrap", action="store_true", help="First blocked cycle only, with no prior history")
    args = parser.parse_args()
    resolve(
        GcsV2HwmStateStore(os.environ["IBKR_V2_PAPER_STATE_GCS_URI"]),
        GcsV2CycleClaimStore(os.environ["IBKR_V2_PAPER_CLAIM_GCS_PREFIX"]),
        args.signal_date, args.orders_placed, confirmed=args.confirm_reconciled,
        now=lambda: datetime.now(timezone.utc),
        bootstrap_nav=float(os.environ["IBKR_V2_PAPER_FROZEN_NAV_USD"]) if args.bootstrap else None,
    )
    print("resolved_by_owner", args.signal_date)


if __name__ == "__main__":
    main()
