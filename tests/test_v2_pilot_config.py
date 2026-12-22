"""Synthetic protected documents for the IB pilot adapter."""

from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal
import json

import pytest
from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError, substitution_digest
from quant_platform_kit.risk.pilot_live_cap import PilotCapBinding, parse_pilot_cap_record
from quant_platform_kit.risk.v2_policy import load_v2_policy

from interactive_brokers_platform.application.v2_pilot_config import load_pilot_config

NOW = datetime(2026, 12, 8, 15, tzinfo=timezone.utc)
SPEC = load_v2_policy()
# Newer IBKR paper accounts have one letter after DU.
ACCOUNT = "DUR" + "0" * 6
BINDING = PilotCapBinding("synthetic", SPEC.spec_digest, "ibkr", "account-key")
COMMON = {
    **asdict(BINDING), "signed_at": "2026-12-07T00:00:00Z",
    "valid_until": "2026-12-09T00:00:00Z", "current_step": 1,
}
CAP = json.dumps({
    **COMMON, "schema_version": "pilot-live-cap.v1", "signed_by": "owner",
    "steps": [{"step": 1, "max_capital": "1000", "max_loss": "50"}],
})
TABLE = {
    "SHY": "SHY", "QLD": "QLD", "QQQ": "QNDX", "GLD": "GLDM",
    "SPY": "SPYM", "IEF": "IEF", "XLK": "XLK", "SCHD": "SCHD",
}
PRODUCTS = {
    "substitution_table": TABLE, "substitution_digest": substitution_digest(TABLE),
    "execution_universe": {"QLD": {"signal_symbol": "QLD", "con_id": 123, "primary_exchange": "TEST"}},
}
LIMITS = {
    **PRODUCTS,
    **COMMON, "schema_version": "pilot-execution-limits.v1", "stage": "A",
    "strategy_version": SPEC.spec["spec_version"], "target_id": "test-target",
    "approval_id": "approval-a", "cap_record_digest": parse_pilot_cap_record(CAP).digest,
    "risk_tier": "BALANCED_COMPOUNDING", "lambda_ref": 0.65, "initial_nav_usd": "1000",
    "max_order_notional_usd": "100", "max_daily_turnover_usd": "300",
    "max_daily_loss_usd": "20", "pnl_tolerance_usd": "0.01",
    "allowed_symbols": ["QLD"], "max_position_usd_by_symbol": {"QLD": "300"},
    "nominal_caps": {"QLD": 0.3}, "product_leverage_factors": {"QLD": 2},
    "total_nominal_exposure_cap": 1, "total_effective_exposure_cap": 1.2, "max_positions": 1,
    "cash_reserve_usd": "2", "fee_buffer_usd": "1", "no_trade_band_bps": 0,
    "max_half_spread_bps": 10, "max_limit_deviation_bps": 50,
    "max_quote_age_seconds": 10, "max_clock_skew_seconds": 2, "max_clock_rtt_ms": 1000,
    "max_facts_age_seconds": 30, "max_fuse_age_seconds": 120,
    "daily_loss_recovery": "next-day-review", "max_loss_reapproval": "owner",
    "stop_recovery": "owner-review", "allowed_quote_sources": ["feed"],
    "fuse_source": "control", "calendar_version": "calendar-a", "risk_acceptance_ids": [],
}


def config(*, cap=CAP, data=LIMITS, now=NOW, accounts=None, mode="paper", approval_id="approval-a"):
    docs = {"pilot-live-cap.v1": cap, "pilot-execution-limits.v1": json.dumps(data)}
    return load_pilot_config(
        read_approved_document=docs.__getitem__, spec=SPEC, now=now, binding=BINDING, ib_gateway_mode=mode,
        accounts_by_key={BINDING.account_key: ACCOUNT} if accounts is None else accounts,
        target_id="test-target", risk_tier="BALANCED_COMPOUNDING", approval_id=approval_id,
    )


def test_load_bound_approval():
    approved = config()
    assert approved.account_id == ACCOUNT
    assert approved.limits.allowed_symbols == {"QLD"}
    assert approved.limits.max_daily_loss_usd == Decimal(20)
    assert approved.limits.max_half_spread_bps * 2 == 20


def test_load_bound_approval_accepts_dur_paper_account():
    dur_account = "DUR000001"
    approved = config(accounts={BINDING.account_key: dur_account})
    assert approved.account_id == dur_account


@pytest.mark.parametrize("step", [1, 2])
def test_reject_matching_approvals_with_an_extra_step(step):
    record = json.loads(CAP)
    record["current_step"] = step
    record["steps"].append({"step": 2, "max_capital": "1000", "max_loss": "50"})
    cap = json.dumps(record)
    data = LIMITS | {"current_step": step, "cap_record_digest": parse_pilot_cap_record(cap).digest}
    with pytest.raises(PilotLimitError, match="PILOT_APPROVAL_INVALID"):
        config(cap=cap, data=data)


@pytest.mark.parametrize("changes", [
    {"account_key": "other"}, {"target_id": "other"}, {"approval_id": "other"},
    {"strategy_version": "other"}, {"cap_record_digest": "invalid"}, {"current_step": 2},
    {"max_daily_turnover_usd": True}, {"max_order_notional_usd": "-1"},
    {"max_daily_loss_usd": None}, {"max_position_usd_by_symbol": {}},
    {"allowed_symbols": ["QUAL"], "max_position_usd_by_symbol": {"QUAL": "300"},
     "nominal_caps": {"QUAL": 0.3}, "product_leverage_factors": {"QUAL": 1}},
    {"strategy_whitelist": ["OTHER"]}, {"risk_tier": "GROWTH_COMPOUNDING"},
    {"max_half_spread_bps": 20}, {"max_quote_age_seconds": 11}, {"max_clock_skew_seconds": 3},
])
def test_reject_invalid_document(changes):
    with pytest.raises(PilotLimitError, match="PILOT_APPROVAL_INVALID"):
        config(data=LIMITS | changes)


@pytest.mark.parametrize("kwargs", [
    {"cap": "{}"}, {"accounts": {}}, {"accounts": {BINDING.account_key: ""}}, {"mode": "live"},
    {"now": NOW.replace(day=9)}, {"data": {k: v for k, v in LIMITS.items() if k != "allowed_symbols"}},
])
def test_reject_missing_or_expired_approval(kwargs):
    with pytest.raises(PilotLimitError, match="PILOT_APPROVAL_INVALID"):
        config(**kwargs)
