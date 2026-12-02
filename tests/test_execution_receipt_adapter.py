from __future__ import annotations

import unittest
from copy import deepcopy

import pytest

from interactive_brokers_platform.application.cycle_result import StrategyCycleResult
from interactive_brokers_platform.application.execution_receipt_adapter import attach_cycle_execution_receipt


REVISION = "a" * 40


def _report() -> dict[str, object]:
    return {
        "platform": "interactive_brokers",
        "strategy_profile": "soxl_soxx_trend_income",
        "dry_run": False,
        "runtime_target": {"execution_mode": "live"},
        "runtime_release_receipt": {
            "attestation_state": "self_attested",
            "strategy_release": {"strategy_revision": REVISION},
        },
    }


class ExecutionReceiptAdapterTest(unittest.TestCase):
    def test_explicit_fill_is_the_only_fill_claim(self) -> None:
        report = _report()

        attach_cycle_execution_receipt(
            report,
            {"orders_filled": [{"symbol": "SOXL", "status": "Filled", "broker_order_id": "73",
                                "quantity": 3, "filled_quantity": 3, "average_fill_price": 52}]},
            {},
            execution_failed=False,
        )

        self.assertEqual(report["execution_receipt"]["outcome"], "filled")

    def test_submission_is_not_reported_as_acknowledged_or_filled(self) -> None:
        report = _report()

        attach_cycle_execution_receipt(
            report,
            {"orders_submitted": [{"symbol": "SOXL"}]},
            {},
            execution_failed=False,
        )

        self.assertEqual(report["execution_receipt"]["outcome"], "submitted")
        self.assertEqual(report["execution_receipt"]["broker_confirmation"], "not_observed")

    def test_pending_order_requires_reconciliation(self) -> None:
        report = _report()

        attach_cycle_execution_receipt(
            report,
            {"orders_pending": [{"symbol": "SOXL"}]},
            {},
            execution_failed=False,
        )

        self.assertEqual(report["execution_receipt"]["outcome"], "reconciliation_required")

    def test_expected_block_is_risk_blocked(self) -> None:
        report = _report()

        attach_cycle_execution_receipt(
            report,
            {"execution_status": "blocked"},
            {},
            execution_failed=False,
        )

        self.assertEqual(report["execution_receipt"]["outcome"], "risk_blocked")

    def test_explicit_no_signal_reason_is_no_signal(self) -> None:
        report = _report()

        attach_cycle_execution_receipt(
            report,
            {},
            {"no_op_reason": "no_signal"},
            execution_failed=False,
        )

        self.assertEqual(report["execution_receipt"]["outcome"], "no_signal")
        self.assertEqual(report["execution_receipt"]["broker_confirmation"], "not_applicable")

    def test_target_diff_below_threshold_is_no_rebalance(self) -> None:
        report = _report()

        attach_cycle_execution_receipt(
            report,
            {"execution_status": "no_op", "no_op_reason": "target_diff_below_threshold"},
            {},
            execution_failed=False,
        )

        self.assertEqual(report["execution_receipt"]["outcome"], "no_rebalance")
        self.assertEqual(report["execution_receipt"]["broker_confirmation"], "not_applicable")

    def test_ambiguous_no_op_reason_stays_no_action(self) -> None:
        report = _report()

        attach_cycle_execution_receipt(
            report,
            {"execution_status": "no_op", "no_op_reason": "outside_execution_window"},
            {},
            execution_failed=False,
        )

        self.assertEqual(report["execution_receipt"]["outcome"], "no_action")

    def test_dry_run_keeps_no_action_even_with_explicit_reason(self) -> None:
        report = _report()
        report["dry_run"] = True

        attach_cycle_execution_receipt(
            report,
            {"no_op_reason": "target_diff_below_threshold"},
            {},
            execution_failed=False,
        )

        self.assertEqual(report["execution_receipt"]["outcome"], "no_action")


@pytest.mark.parametrize("revision", [None, "abc1234", "A" * 40])
def test_attested_invalid_revision_still_rejects_receipt(revision):
    report = _report()
    report["runtime_release_receipt"]["strategy_release"]["strategy_revision"] = revision

    with pytest.raises(ValueError, match="strategy_revision must be"):
        attach_cycle_execution_receipt(report, {}, {}, execution_failed=False)

    assert "execution_receipt" not in report


def test_missing_attestation_is_not_treated_as_legacy():
    report = _report()
    del report["runtime_release_receipt"]

    with pytest.raises(ValueError, match="strategy_revision must be"):
        attach_cycle_execution_receipt(report, {}, {}, execution_failed=False)

    assert "execution_receipt" not in report


@pytest.mark.parametrize("profile", ["soxl_soxx_trend_income", "tqqq_growth_income"])
@pytest.mark.parametrize("execution_status", ["executed", "blocked"])
def test_legacy_request_preserves_cycle_result_without_receipt(
    strategy_module_factory, monkeypatch, profile, execution_status
):
    module = strategy_module_factory(STRATEGY_PROFILE=profile, IBKR_DRY_RUN_ONLY="false")
    observed = {"cycles": 0, "notifications": []}
    submitted_count = 1 if execution_status == "executed" else 0
    result = "OK - executed" if submitted_count else "Blocked - no equity"

    def run_cycle(**_kwargs):
        observed["cycles"] += 1
        return StrategyCycleResult(
            result=result,
            execution_summary={
                "execution_status": execution_status,
                "orders_submitted": [{"symbol": "TEST"}] if submitted_count else [],
                **({"no_op_reason": "no_equity"} if not submitted_count else {}),
            },
            reconciliation_record_path="/tmp/offline-reconciliation.json",
        )

    def persist_report(report, **_kwargs):
        observed["report"] = deepcopy(report)
        return "/tmp/offline-runtime-report.json"

    monkeypatch.setattr(module, "is_market_open_now", lambda **_kwargs: True)
    monkeypatch.setattr(module, "load_strategy_plugin_signals", lambda: ((), None))
    monkeypatch.setattr(module, "run_strategy_core", run_cycle)
    monkeypatch.setattr(module, "persist_execution_report", persist_report)
    monkeypatch.setattr(
        module,
        "_publish_runtime_failure_notification",
        lambda **kwargs: observed["notifications"].append(type(kwargs["exc"]).__name__),
    )

    # Keep the real report builder, receipt adapter, and HTTP handler connected.
    response = module.app.test_client().post("/run")

    assert response.status_code == 200
    assert response.get_data(as_text=True) == result
    assert observed["cycles"] == 1
    assert observed["notifications"] == []
    report = observed["report"]
    assert report["runtime_release_receipt"]["attestation_state"] == "legacy_unattested"
    assert report["runtime_release_receipt"]["missing"] == ["strategy_release"]
    assert "execution_receipt" not in report
    assert report["summary"]["execution_status"] == execution_status
    assert report["summary"]["orders_submitted_count"] == submitted_count
    assert report["artifacts"]["reconciliation_record_path"] == "/tmp/offline-reconciliation.json"
    assert report["status"] == ("ok" if submitted_count else "error")
    if submitted_count:
        assert report["errors"] == []
    else:
        assert report["diagnostics"]["failure_category"] == "strategy_execution_blocked"
        assert report["errors"][0]["stage"] == "strategy_execution"


def test_partial_submission_before_guard_refusal_is_not_no_action(tmp_path):
    """Orders accepted before a same-cycle guard refusal stay receipt evidence."""

    from types import SimpleNamespace

    from quant_platform_kit.common.models import OrderIntent
    from quant_platform_kit.execution import SessionGuardRejected

    from tests.synthetic_account_refresh import SyntheticAccountRefresh
    from tests.test_execution_service import (
        _signal_metadata,
        execute_rebalance,
        translate,
    )

    class FakeIB(SyntheticAccountRefresh):
        def openTrades(self):
            return []

        reqAllOpenOrders = openTrades

        def accountValues(self):
            return [
                SimpleNamespace(tag="AvailableFunds", currency="USD", value="5000"),
                SimpleNamespace(tag="SettledCash", currency="USD", value="5000", account="DU00000003"),
            ]

    submitted = []

    def fake_submit_order_intent(_ib, intent):
        submitted.append(intent)
        if len(submitted) == 1:
            return SimpleNamespace(broker_order_id="1", status="Submitted")
        raise SessionGuardRejected("FUSE_SESSION_BLOCKED")

    trade_logs, execution_summary = execute_rebalance(
        FakeIB(),
        {"VOO": 0.5, "QQQ": 0.5},
        {},
        {"peak_equity_usd": 5000.0, "equity": 5000.0, "buying_power": 5000.0},
        fetch_quote_snapshots=lambda _ib, symbols: {
            symbol: SimpleNamespace(last_price=100.0) for symbol in symbols
        },
        submit_order_intent=fake_submit_order_intent,
        order_intent_cls=OrderIntent,
        acquire_execution_claim=lambda: True,
        translator=translate,
        strategy_symbols=["VOO", "QQQ"],
        strategy_profile="tech_communication_pullback_enhancement",
        signal_metadata=_signal_metadata(
            {"VOO": 0.5, "QQQ": 0.5},
            risk_symbols=("VOO", "QQQ"),
            trade_date="2026-04-01",
            snapshot_as_of="2026-03-31",
        ),
        dry_run_only=False,
        cash_reserve_ratio=0.0,
        rebalance_threshold_ratio=0.02,
        limit_buy_premium=1.0,
        sell_settle_delay_sec=0,
        execution_lock_dir=tmp_path,
        return_summary=True,
    )

    assert len(submitted) == 2
    assert execution_summary["session_guard_rejected"] == "FUSE_SESSION_BLOCKED"
    assert execution_summary["no_op_reason"] == "FUSE_SESSION_BLOCKED"
    # The first order was accepted (IBKR reports "Submitted"; the platform
    # correctly keeps it pending confirmation) and must not disappear.
    assert len(execution_summary["orders_pending"]) == 1
    assert execution_summary["orders_pending"][0]["symbol"] == "VOO"
    assert execution_summary["execution_status"] == "pending_reconciliation"
    assert "session_guard_rejected:FUSE_SESSION_BLOCKED" in execution_summary["skipped_reasons"]
    assert any("session_guard_rejected:FUSE_SESSION_BLOCKED" in log for log in trade_logs)

    report = _report()
    attach_cycle_execution_receipt(report, execution_summary, {}, execution_failed=False)

    # A partially submitted cycle is reconciliation evidence, never no_action.
    assert report["execution_receipt"]["outcome"] == "reconciliation_required"
    assert report["execution_receipt"]["broker_confirmation"] == "reconciliation_required"
