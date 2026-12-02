from tests.synthetic_account_refresh import SyntheticAccountRefresh, with_synthetic_account_refresh
import json
import sys
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pandas_market_calendars

from tests.conftest import synthetic_account_submission

import pytest

from interactive_brokers_platform.application.execution_service import execute_rebalance
from interactive_brokers_platform.application.reconciliation_service import build_reconciliation_record
from interactive_brokers_platform.application.runtime_broker_adapters import build_runtime_broker_adapters
from quant_platform_kit.common.execution_state import ExecutionMarkerStore

from interactive_brokers_platform.application.rebalance_service import (
    _record_execution_marker,
    _resolve_reconciliation_mode,
    _should_suppress_noop_notification,
    _should_record_execution_marker,
    _snapshot_to_portfolio_view,
    _strategy_dashboard_text,
    run_strategy_core,
)
from interactive_brokers_platform.application.runtime_dependencies import IBKRRebalanceConfig
from interactive_brokers_platform.notifications.renderers import (
    _build_notification_trade_lines,
    build_dashboard,
    render_trade_notification,
)
from interactive_brokers_platform.notifications.telegram import build_translator


def _run_with_synthetic_account_nlv(*, account_nlv, **kwargs):
    """Exercise runtime ports with explicitly qualified synthetic account NAV."""
    from interactive_brokers_platform.application.rebalance_service import _legacy_portfolio_snapshot
    from interactive_brokers_platform.application.runtime_dependencies import IBKRRebalanceRuntime
    from quant_platform_kit.common.port_adapters import CallableNotificationPort, CallablePortfolioPort

    read_portfolio = kwargs.pop("get_current_portfolio")

    def read_snapshot(ib):
        positions, values = read_portfolio(ib)
        snapshot = _legacy_portfolio_snapshot(ib, get_current_portfolio=lambda _ib: (positions, values))
        # Rule A needs the explicit fake peak retained from this same snapshot read.
        return replace(snapshot, metadata={
            **({"peak_equity_usd": values["peak_equity_usd"]} if "peak_equity_usd" in values else {}),
            "broker_net_liquidation": account_nlv,
            "total_equity_source": "broker_net_liquidation",
        })

    runtime = IBKRRebalanceRuntime(
        connect_ib=kwargs.pop("connect_ib"),
        portfolio_port_factory=lambda ib: CallablePortfolioPort(lambda: read_snapshot(ib)),
        compute_signals=kwargs.pop("compute_signals"),
        execute_rebalance=kwargs.pop("execute_rebalance"),
        notifications=CallableNotificationPort(kwargs.pop("send_tg_message")),
    )
    return run_strategy_core(runtime=runtime, **kwargs)


def test_heartbeat_uses_broker_total_without_changing_strategy_equity():
    from datetime import datetime, timezone

    snapshot = SimpleNamespace(
        as_of=datetime(2026, 9, 25, 14, 0, tzinfo=timezone.utc),
        positions=(), total_equity=250.0, buying_power=100.0,
        metadata={
            "currency": "USD", "market_currency_cash": 100.0,
            "broker_net_liquidation": 2500.0,
            "total_equity_source": "broker_net_liquidation",
        },
    )
    _positions, account_values = _snapshot_to_portfolio_view(snapshot)
    assert account_values["equity"] == 250.0
    assert account_values["heartbeat_account_snapshot"]["net_assets"] == 2500.0
    assert account_values["heartbeat_account_snapshot"]["available_cash"] == 100.0


@pytest.mark.parametrize("observed_at", [
    "2026-11-04T00:00:00+00:00", "2020-01-01T00:00:00Z", None, "invalid",
])
def test_snapshot_portfolio_preserves_drawdown_observation_evidence(observed_at):
    metadata = {
        "broker_net_liquidation": 40000.0,
        "total_equity_source": "broker_net_liquidation",
        "drawdown_from_peak": 0.2,
        "drawdown_from_peak_observed_at": observed_at,
    }
    snapshot = SimpleNamespace(positions=(), total_equity=250.0, metadata=metadata.copy())

    _positions, account_values = _snapshot_to_portfolio_view(snapshot)

    assert "drawdown_from_peak_observed_at" in account_values
    assert account_values["drawdown_from_peak_observed_at"] == observed_at
    assert account_values["drawdown_from_peak"] == 0.2
    assert account_values["account_equity_usd"] == 40000.0
    assert snapshot.metadata == metadata


def test_snapshot_portfolio_does_not_invent_drawdown_observation_time():
    snapshot = SimpleNamespace(positions=(), metadata={"drawdown_from_peak": 0.2})

    _positions, account_values = _snapshot_to_portfolio_view(snapshot)

    assert "drawdown_from_peak_observed_at" not in account_values


def test_no_trade_heartbeat_respects_window_and_notification_policy():
    idle = {"actionable": False, "risk_flags": ()}
    assert not _should_suppress_noop_notification(idle, order_count=0, notify_no_trade_cycles=True)
    assert _should_suppress_noop_notification(idle, order_count=0, notify_no_trade_cycles=False)
    assert _should_suppress_noop_notification(
        {"no_op_reason": "outside_execution_window"}, order_count=0,
        notify_no_trade_cycles=True,
    )


def test_failed_snapshot_heartbeat_does_not_claim_no_rebalance(tmp_path):
    messages = []

    class FakeIB:
        def isConnected(self):
            return True

        def disconnect(self):
            pass

    run_strategy_core(
        connect_ib=FakeIB,
        get_current_portfolio=lambda _ib: ({}, {"equity": 1000.0, "buying_power": 500.0}),
        compute_signals=lambda _ib, _holdings: (
            None, "", False, "", {
                "strategy_profile": "synthetic",
                "snapshot_guard_decision": "fail_closed",
                "fail_reason": "feature snapshot computation failed: TypeError",
            },
        ),
        execute_rebalance=lambda *_args, **_kwargs: pytest.fail("unexpected execution"),
        send_tg_message=messages.append,
        translator=build_translator("zh"),
        separator="---",
        strategy_display_name="Synthetic",
        reconciliation_output_path=tmp_path / "record.json",
    )
    assert messages
    assert "未生成策略调仓决策" in messages[0]
    assert "无需调仓" not in messages[0]
    assert "本轮未执行" not in messages[0]
    assert "TypeError" in messages[0]


def _weight_allocation(targets, *, risk_symbols=(), income_symbols=(), safe_haven_symbols=()):
    return {
        "target_mode": "weight",
        "strategy_symbols": tuple(targets.keys()),
        "risk_symbols": tuple(risk_symbols),
        "income_symbols": tuple(income_symbols),
        "safe_haven_symbols": tuple(safe_haven_symbols),
        "targets": dict(targets),
    }


def _build_test_translator():
    templates = {
        "heartbeat_title": "heartbeat",
        "rebalance_title": "rebalance",
        "no_trades": "no trades",
        "signal_decision_unavailable": "strategy rebalance decision unavailable",
        "existing_status": "pre-existing status",
        "equity": "equity",
        "buying_power": "buying_power",
        "empty_positions": "(empty positions)",
        "empty_target_weights": "(empty target positions)",
        "account_summary_title": "Account Summary",
        "positions_title": "Current Positions",
        "execution_summary_title": "Execution Summary",
        "target_weights_title": "Target Weights",
        "strategy_label": "strategy={name}",
        "strategy_profile_detail": "strategy_profile={profile}",
        "regime_detail": "regime={value}",
        "breadth_detail": "breadth={value}",
        "target_stock_detail": "target_stock={value}",
        "realized_stock_detail": "realized_stock={value}",
        "safe_haven_target_detail": "safe_haven_target={value}",
        "snapshot_decision_detail": "snapshot_decision={value}",
        "snapshot_as_of_detail": "snapshot_as_of={value}",
        "snapshot_age_days_detail": "snapshot_age_days={value}",
        "snapshot_file_ts_detail": "snapshot_file_ts={value}",
        "snapshot_path_detail": "snapshot_path={value}",
        "config_source_detail": "config_source={value}",
        "target_diff_summary": "target_changes {details}",
        "same_day_execution_locked_notice": "same_day_execution_locked_notice {mode} {trade_date} {snapshot_date}",
        "dry_run_snapshot_prices": "dry_run_snapshot_prices count={count} symbols={symbols}",
        "price_fallback_prices": "price_fallback_prices count={count} symbols={symbols}",
        "no_order_plan_reason": "no_order_plan_reason {reason}",
        "no_order_below_minimum": "below minimum order amount",
        "dry_run_buy_batch": "dry_run_buy_batch count={count} details={details}",
        "dry_run_sell_batch": "dry_run_sell_batch count={count} details={details}",
        "submitted_buy_batch": "submitted_buy_batch count={count} details={details}",
        "submitted_sell_batch": "submitted_sell_batch count={count} details={details}",
        "filled_buy_batch": "filled_buy_batch count={count} details={details}",
        "filled_sell_batch": "filled_sell_batch count={count} details={details}",
        "partial_buy_batch": "partial_buy_batch count={count} details={details}",
        "partial_sell_batch": "partial_sell_batch count={count} details={details}",
        "deferred_buy_batch": "deferred_buy_batch details={details}",
        "deferred_sell_batch": "deferred_sell_batch details={details}",
        "failed_buy_batch": "failed_buy_batch details={details}",
        "failed_sell_batch": "failed_sell_batch details={details}",
        "skip_reason_quantity_zero": "quantity_zero",
        "skip_reason_cancelled": "order cancelled",
        "skip_reason_submit_failed": "submit_failed",
        "skip_order_detail": "{symbol} ({reason})",
        "skip_order_detail_with_qty": "{symbol} {quantity} ({reason})",
    }

    def translate(key, **kwargs):
        template = templates.get(key, key)
        return template.format(**kwargs) if kwargs else template

    return translate


def test_execution_marker_is_not_recorded_for_blocked_execution_with_trade_logs():
    config = IBKRRebalanceConfig(
        translator=_build_test_translator(),
        separator="---",
        execution_dedup_enabled=True,
    )

    assert not _should_record_execution_marker(
        trade_logs=("broker submission failed",),
        execution_summary={
            "execution_status": "blocked",
            "orders_skipped": [{"reason": "submit_failed"}],
        },
        config=config,
    )


def test_execution_marker_is_recorded_after_accepted_order():
    config = IBKRRebalanceConfig(
        translator=_build_test_translator(),
        separator="---",
        execution_dedup_enabled=True,
    )

    assert _should_record_execution_marker(
        trade_logs=("order submitted",),
        execution_summary={
            "execution_status": "executed",
            "orders_submitted": [{"symbol": "AAA", "status": "Submitted"}],
        },
        config=config,
    )


def test_execution_marker_is_recorded_while_broker_order_is_pending_reconciliation():
    config = IBKRRebalanceConfig(
        translator=_build_test_translator(),
        separator="---",
        execution_dedup_enabled=True,
    )

    assert _should_record_execution_marker(
        trade_logs=("order awaiting broker confirmation",),
        execution_summary={
            "execution_status": "pending_reconciliation",
            "orders_pending": [{"symbol": "AAA", "status": "Submitted"}],
        },
        config=config,
    )


def test_execution_marker_is_recorded_after_partial_submission_success():
    config = IBKRRebalanceConfig(
        translator=_build_test_translator(),
        separator="---",
        execution_dedup_enabled=True,
    )

    assert _should_record_execution_marker(
        trade_logs=("one order submitted", "one order rejected"),
        execution_summary={
            "execution_status": "executed",
            "orders_submitted": [{"symbol": "AAA", "status": "Submitted"}],
            "skipped_reasons": ["submit_failed:BBB:Rejected"],
        },
        config=config,
    )


def test_execution_marker_preserves_legacy_trade_log_fallback():
    config = IBKRRebalanceConfig(
        translator=_build_test_translator(),
        separator="---",
        execution_dedup_enabled=True,
    )

    assert _should_record_execution_marker(
        trade_logs=("legacy order submitted",),
        execution_summary=None,
        config=config,
    )


def test_execution_marker_preserves_legacy_trade_log_fallback_with_minimal_summary():
    config = IBKRRebalanceConfig(
        translator=_build_test_translator(),
        separator="---",
        execution_dedup_enabled=True,
    )

    assert _should_record_execution_marker(
        trade_logs=("legacy order submitted",),
        execution_summary={"adapter_metadata": {"source": "legacy"}},
        config=config,
    )


def test_execution_marker_write_failure_is_alerted_and_logged(capsys):
    store = Mock(spec=("record_marker",))
    store.record_marker.side_effect = PermissionError("synthetic marker failure")
    config = IBKRRebalanceConfig(
        translator=_build_test_translator(),
        separator="---",
        execution_dedup_enabled=True,
        execution_state_store=store,
    )
    alerts = []

    _record_execution_marker(
        config=config,
        marker_key="synthetic-marker-key",
        signal_metadata={"trade_date": "2026-04-01", "effective_date": "2026-04-02"},
        trade_logs=("order submitted",),
        execution_summary={"action_done": True},
        send_notification=alerts.append,
    )

    assert alerts
    assert "IBKR execution marker write failed" in alerts[0]
    assert "synthetic-marker-key" in alerts[0]
    assert "PermissionError: synthetic marker failure" in alerts[0]
    output = capsys.readouterr().out
    assert "Execution marker write failed" in output
    assert "Traceback (most recent call last)" in output


def test_execution_marker_alert_failure_does_not_escape(capsys):
    store = Mock(spec=("record_marker",))
    store.record_marker.side_effect = PermissionError("synthetic marker failure")
    config = IBKRRebalanceConfig(
        translator=_build_test_translator(),
        separator="---",
        execution_dedup_enabled=True,
        execution_state_store=store,
    )

    _record_execution_marker(
        config=config,
        marker_key="synthetic-marker-key",
        signal_metadata={"trade_date": "2026-04-01"},
        trade_logs=("order submitted",),
        execution_summary={"action_done": True},
        send_notification=Mock(side_effect=RuntimeError("synthetic alert failure")),
    )

    assert "execution_marker_alert_failed" in capsys.readouterr().out


def test_build_dashboard_localizes_strategy_details():
    dashboard = build_dashboard(
        positions={},
        account_values={"equity": 1000.0, "buying_power": 500.0},
        signal_desc="保持观望",
        status_desc="breadth=0.0%",
        strategy_profile="global_etf_rotation",
        target_weights={},
        signal_metadata={
            "regime": "risk_off",
            "breadth_ratio": 0.0,
            "target_stock_weight": 0.0,
            "realized_stock_weight": 0.0,
            "snapshot_as_of": None,
            "snapshot_guard_decision": "proceed",
            "snapshot_age_days": 8,
            "feature_snapshot_path": "gs://bucket/snapshot.csv",
            "strategy_config_source": "external_config",
            "allocation": _weight_allocation({}, safe_haven_symbols=("BOXX",)),
        },
        translator=build_translator("zh"),
        separator="---",
        strategy_display_name="全球 ETF 轮动",
    )

    assert "🧭 策略: 全球 ETF 轮动" in dashboard
    assert "📊 账户摘要" in dashboard
    assert "💼 当前持仓" in dashboard
    assert "🧾 执行摘要" in dashboard
    assert "目标持仓" in dashboard
    assert "市场阶段=risk_off" in dashboard
    assert "快照路径" not in dashboard
    assert "配置来源" not in dashboard
    assert "快照账龄" not in dashboard


def test_reconciliation_mode_uses_execution_summary_live_mode():
    config = IBKRRebalanceConfig(
        translator=_build_test_translator(),
        separator="---",
        execution_mode="paper",
    )

    assert _resolve_reconciliation_mode(
        config,
        signal_metadata={"dry_run_only": False},
        execution_summary={"mode": "live"},
    ) == "live"


def test_build_dashboard_localizes_snapshot_guard_text_for_zh():
    dashboard = build_dashboard(
        positions={},
        account_values={"equity": 1000.0, "buying_power": 500.0},
        signal_desc="feature snapshot guard blocked execution",
        status_desc="fail_closed | reason=feature_snapshot_path_missing",
        strategy_profile="tech_communication_pullback_enhancement",
        target_weights={},
        signal_metadata={
            "allocation": _weight_allocation({}, safe_haven_symbols=("BOXX",)),
        },
        translator=build_translator("zh"),
        separator="---",
        strategy_display_name="科技通信回调增强",
        status_icon="🛑",
    )

    assert "🛑 关闭执行\n  - 原因=缺少特征快照路径" in dashboard
    assert "🎯 特征快照校验阻止执行" in dashboard


def test_build_dashboard_localizes_qqq_tech_diagnostics_for_zh():
    dashboard = build_dashboard(
        positions={},
        account_values={"equity": 1000.0, "buying_power": 500.0},
        signal_desc=(
            "regime=soft_defense breadth=41.2% benchmark_trend=down "
            "target_stock=60.0% realized_stock=60.0% selected=8 top=CIEN(0.92)"
        ),
        status_desc="regime=soft_defense | breadth=41.2% | target_stock=60.0% | realized_stock=60.0%",
        strategy_profile="tech_communication_pullback_enhancement",
        target_weights={},
        signal_metadata={
            "allocation": _weight_allocation({}, safe_haven_symbols=("BOXX",)),
        },
        translator=build_translator("zh"),
        separator="---",
        strategy_display_name="科技通信回调增强",
    )

    assert "🐤 市场阶段=软防御\n  - 市场宽度=41.2%" in dashboard
    assert "  - 目标股票仓位=60.0%" in dashboard
    assert "  - 实际股票仓位=60.0%" in dashboard
    assert "基准趋势=向下" in dashboard
    assert "入选标的数=8 前排标的=CIEN(0.92)" in dashboard


def test_notification_trade_lines_suppress_runtime_diagnostic_tail_for_zh():
    lines = _build_notification_trade_lines(
        [
            (
                "执行配置=soxl_soxx_trend_income | 市场阶段=<none> | 宽度=0.0% | "
                "目标股票仓位=0.0% | 实际股票仓位=0.0% | 快照日期=<none> | 交易日=<none>"
            )
        ],
        execution_summary={},
        translator=build_translator("zh"),
    )

    assert lines == []


def test_notification_trade_lines_include_no_order_reason_for_small_account_zh():
    lines = _build_notification_trade_lines(
        [],
        execution_summary={"no_op_reason": "min_notional:BOXX,QQQ,TQQQ"},
        translator=build_translator("zh"),
    )

    assert lines == ["未下单：低于最小订单金额（BOXX,QQQ,TQQQ）"]


def test_notification_trade_lines_include_no_order_reason_for_small_account_en():
    lines = _build_notification_trade_lines(
        [],
        execution_summary={"no_op_reason": "min_notional:BOXX,QQQ,TQQQ"},
        translator=build_translator("en"),
    )

    assert lines == ["No order: below minimum order amount (BOXX,QQQ,TQQQ)"]


def test_trade_notification_localizes_compact_signal_state_for_zh_and_en():
    common_kwargs = dict(
        dashboard="",
        strategy_dashboard="",
        trade_logs=[],
        execution_summary={},
        signal_desc="entry",
        status_desc="entry",
        status_icon="🐤",
        separator="---",
        strategy_display_name="TQQQ Growth Income",
        extra_notification_lines=(),
    )

    zh_notification = render_trade_notification(
        **common_kwargs,
        translator=build_translator("zh"),
    )
    en_notification = render_trade_notification(
        **common_kwargs,
        translator=build_translator("en"),
    )

    assert "🎯 入场信号" not in zh_notification.compact_text
    assert "🎯 Entry Signal" not in en_notification.compact_text


def test_run_strategy_core_passes_signal_metadata_to_execution(monkeypatch):
    from datetime import datetime, timezone
    from interactive_brokers_platform.notifications import unified_adapter as adapter
    from quant_platform_kit.notifications.unified_contract import NotificationEvent
    candidates = []
    monkeypatch.setattr(adapter, "event_for", lambda kind, **kwargs: NotificationEvent(
        kind, datetime.now(timezone.utc), platform_id="ibkr", opaque_account_uid="synthetic-account",
        target_id="synthetic-target", strategy_profile="synthetic-strategy", source_run_id="synthetic-run"))
    monkeypatch.setattr(adapter, "_checked_candidate", lambda fact, **kwargs: candidates.append(fact) or True)
    monkeypatch.setattr(adapter, "recover_incidents", lambda *args, **kwargs: None)
    observed = {"messages": [], "strategy_symbols": None}

    class FakeIB:
        def isConnected(self):
            return True

        def disconnect(self):
            observed["disconnected"] = True

    def fake_execute_rebalance(
        _ib,
        _weights,
        _positions,
        _account_values,
        *,
        strategy_symbols=None,
        signal_metadata=None,
        acquire_execution_claim=None,
        account_execution_session=None,
    ):
        observed["account_execution_session"] = account_execution_session
        observed["strategy_symbols"] = strategy_symbols
        observed["signal_metadata"] = signal_metadata
        return []

    result = run_strategy_core(
        connect_ib=lambda: FakeIB(),
        get_current_portfolio=lambda _ib: ({}, {"equity": 1000.0, "buying_power": 500.0}),
        compute_signals=lambda _ib, _holdings: (
            {"AAA": 0.9, "BOXX": 0.1},
            "signal",
            False,
            "breadth=60.0%",
            {
                "managed_symbols": ("AAA", "BOXX"),
                "status_icon": "📏",
                "signal_date": "2026-04-01",
                "effective_date": "2026-04-02",
                "execution_timing_contract": "next_trading_day",
                "execution_annotations": {
                    "dashboard_text": (
                        "📌 Strategy portfolio\n"
                        "  - Total assets (strategy symbols + cash): $1,000.00\n"
                        "  - Buying power: $500.00\n"
                        "💼 Strategy holdings\n"
                        "  - AAA: $0.00 / 0 shares\n"
                        "  - BOXX: $0.00 / 0 shares"
                    )
                },
                "allocation": _weight_allocation(
                    {"AAA": 0.9, "BOXX": 0.1},
                    risk_symbols=("AAA",),
                    safe_haven_symbols=("BOXX",),
                ),
            },
        ),
        execute_rebalance=fake_execute_rebalance,
        send_tg_message=lambda message: observed["messages"].append(message),
        config=IBKRRebalanceConfig(
            translator=_build_test_translator(),
            separator="---",
            strategy_display_name="Global ETF Rotation",
            notify_no_trade_cycles=False,
        ),
    )

    assert result.result == "OK - executed"
    assert observed["account_execution_session"] is None
    assert observed["strategy_symbols"] == ("AAA", "BOXX")
    assert observed["signal_metadata"]["managed_symbols"] == ("AAA", "BOXX")
    assert observed["messages"] == []
    assert len(candidates) == 1 and candidates[0]["event_kind"] == "routine_cycle"


def test_run_strategy_core_writes_reconciliation_record(tmp_path):
    observed = {"messages": []}

    class FakeIB:
        def isConnected(self):
            return True

        def disconnect(self):
            return None

    output_path = tmp_path / "reconciliation.json"

    result = run_strategy_core(
        connect_ib=lambda: FakeIB(),
        get_current_portfolio=lambda _ib: ({}, {"equity": 1000.0, "buying_power": 500.0}),
        compute_signals=lambda _ib, _holdings: (
            {"AAA": 0.6, "BOXX": 0.4},
            "signal",
            False,
            "breadth=41.0%",
            {
                "strategy_profile": "tech_communication_pullback_enhancement",
                "managed_symbols": ("AAA", "BOXX"),
                "status_icon": "🧲",
                "trade_date": "2026-04-01",
                "snapshot_as_of": "2026-03-31",
                "snapshot_guard_decision": "proceed",
                "regime": "soft_defense",
                "breadth_ratio": 0.41,
                "target_stock_weight": 0.6,
                "realized_stock_weight": 0.6,
                "safe_haven_weight": 0.4,
                "safe_haven_symbol": "BOXX",
                "dry_run_only": True,
                "allocation": _weight_allocation(
                    {"AAA": 0.6, "BOXX": 0.4},
                    risk_symbols=("AAA",),
                    safe_haven_symbols=("BOXX",),
                ),
            },
        ),
        execute_rebalance=lambda *_args, **_kwargs: (
            ["DRY_RUN buy AAA 1 @100.00"],
            {
                "mode": "dry_run",
                "execution_status": "executed",
                "orders_submitted": [{"symbol": "AAA", "side": "buy", "quantity": 1, "status": "dry_run"}],
                "orders_filled": [],
                "orders_partially_filled": [],
                "orders_skipped": [],
                "skipped_reasons": [],
                "residual_cash_estimate": 400.0,
                "realized_safe_haven_weight": 0.4,
                "price_source_mode": "mixed_market_quote_snapshot_close",
                "snapshot_price_fallback_used": True,
                "snapshot_price_fallback_count": 1,
                "snapshot_price_fallback_symbols": ["AAA"],
                "target_vs_current": [{"symbol": "AAA", "current_weight": 0.0, "target_weight": 0.6, "delta_weight": 0.6}],
            },
        ),
        send_tg_message=lambda message: observed["messages"].append(message),
        translator=_build_test_translator(),
        separator="---",
        strategy_display_name="Tech/Communication Pullback Enhancement",
        reconciliation_output_path=output_path,
    )

    assert result.result == "OK - executed"
    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert payload["strategy_profile"] == "tech_communication_pullback_enhancement"
    assert payload["snapshot_as_of"] == "2026-03-31"
    assert payload["orders_submitted"][0]["symbol"] == "AAA"
    assert payload["snapshot_price_fallback_used"] is True
    assert payload["snapshot_price_fallback_symbols"] == ["AAA"]
    assert "dry_run_buy_batch count=1 details=AAA 1" in observed["messages"][0]
    assert "target_changes AAA +60.0%" not in observed["messages"][0]
    assert "DRY_RUN buy AAA 1 @100.00" not in observed["messages"][0]
    assert "目标差异" not in observed["messages"][0]


def test_run_strategy_core_persists_risk_block_without_execution_or_claim(tmp_path):
    class FakeIB:
        def isConnected(self):
            return True

        def disconnect(self):
            return None

    def execution_must_not_run(*_args, **_kwargs):
        raise AssertionError("risk rejection must not execute or claim")

    output_path = tmp_path / "reconciliation.json"
    notifications = []
    claim_store = Mock(has_marker=Mock(return_value=False), claim_marker=Mock(side_effect=AssertionError("risk rejection must not claim")))
    result = run_strategy_core(
        connect_ib=lambda: FakeIB(),
        get_current_portfolio=lambda _ib: ({}, {"equity": 1000.0, "buying_power": 1000.0}),
        compute_signals=lambda _ib, _holdings: (
            None,
            "risk blocked",
            False,
            "risk gate rejected",
            {
                "strategy_profile": "soxl_soxx_trend_income",
                "execution_blocked_reason": "rejected:too_many_positions",
                "notification_context": {"status": {"code": "existing_status"}},
            },
        ),
        execute_rebalance=execution_must_not_run,
        send_tg_message=notifications.append,
        config=IBKRRebalanceConfig(
            translator=_build_test_translator(),
            separator="---",
            execution_dedup_enabled=True,
            execution_state_store=claim_store,
            reconciliation_output_path=output_path,
        ),
    )

    assert result.result == "Blocked - rejected:too_many_positions"
    claim_store.claim_marker.assert_not_called()
    assert notifications and "pre-existing status" in notifications[0]
    assert "rejected:too_many_positions" in notifications[0]
    assert result.execution_summary == {
        "execution_status": "blocked",
        "no_op_reason": "rejected:too_many_positions",
    }
    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert payload["execution_status"] == "blocked"
    assert payload["no_op_reason"] == "rejected:too_many_positions"


def test_run_strategy_core_propagates_blocked_execution_status(tmp_path):
    class FakeIB:
        def isConnected(self):
            return True

        def disconnect(self):
            return None

    reason = "submit_failed:AAA:Rejected"
    result = run_strategy_core(
        connect_ib=lambda: FakeIB(),
        get_current_portfolio=lambda _ib: ({}, {"equity": 1000.0, "buying_power": 1000.0}),
        compute_signals=lambda _ib, _holdings: (
            {"AAA": 1.0},
            "signal",
            False,
            "breadth=60.0%",
            {
                "strategy_profile": "tech_communication_pullback_enhancement",
                "managed_symbols": ("AAA",),
                "trade_date": "2026-04-01",
                "snapshot_as_of": "2026-03-31",
                "allocation": _weight_allocation({"AAA": 1.0}, risk_symbols=("AAA",)),
            },
        ),
        execute_rebalance=lambda *_args, **_kwargs: (
            [f"failed {reason}"],
            {
                "execution_status": "blocked",
                "no_op_reason": reason,
                "orders_submitted": [],
                "orders_filled": [],
                "orders_partially_filled": [],
                "orders_skipped": [{"symbol": "AAA", "reason": "Rejected"}],
                "skipped_reasons": [reason],
            },
        ),
        send_tg_message=lambda _message: None,
        config=IBKRRebalanceConfig(
            translator=_build_test_translator(),
            separator="---",
            notify_no_trade_cycles=False,
            reconciliation_output_path=tmp_path / "reconciliation.json",
        ),
    )

    assert result.result == f"Blocked - {reason}"
    assert result.execution_summary["execution_status"] == "blocked"


def test_trade_notification_keeps_detailed_logs_out_of_compact_message():
    notification = render_trade_notification(
        dashboard="📌 Strategy portfolio\n  - Total assets: $1,000.00",
        strategy_dashboard=(
            "📌 Strategy portfolio\n"
            "  - Total assets: $1,000.00\n"
            "⏱ Timing: 2026-04-01 -> 2026-04-02 (next trading day)"
        ),
        trade_logs=[
            (
                "execution_profile=tqqq_growth_income | regime=<none> | breadth=0.0% | "
                "target_stock=0.0% | realized_stock=0.0% | snapshot_as_of=<none> | trade_date=2026-04-02"
            )
        ],
        execution_summary={"no_op_reason": "min_notional:QQQ,TQQQ"},
        signal_desc="entry | small account warning",
        status_desc="entry",
        status_icon="🐤",
        translator=_build_test_translator(),
        separator="---",
        strategy_display_name="TQQQ Growth Income",
        extra_notification_lines=(
            "🆔 Account: U00000003",
            "🧩 Plugin: Crisis Watch Notice | enabled: yes | status: no crisis detected | notice: no action",
        ),
    )

    assert "execution_profile=tqqq_growth_income" in notification.detailed_text
    assert "execution_profile=tqqq_growth_income" not in notification.compact_text
    assert "Total assets: $1,000.00" in notification.compact_text
    assert "📌 Strategy portfolio" not in notification.compact_text
    assert "⏱ Timing:" not in notification.compact_text
    assert "no_order_plan_reason below minimum order amount (QQQ,TQQQ)" in notification.compact_text
    assert "🆔 Account: U00000003" not in notification.compact_text
    assert "🧩 Plugin:" not in notification.compact_text


def test_trade_notification_compact_copy_keeps_nonzero_holdings_and_order_status():
    notification = render_trade_notification(
        dashboard="detailed dashboard",
        strategy_dashboard=(
            "📌 策略账户概览\n"
            "  - 总资产（策略净值）: $572.66\n"
            "  - 购买力: $572.66\n"
            "💼 策略持仓\n  - TQQQ: $240.54 / 3股"
        ),
        trade_logs=(
            "ℹ️ [买入说明] QQQM 低于一股价格",
            "📏 整数股偏离：QQQM -43.6pp",
        ),
        execution_summary={
            "mode": "live",
            "execution_status": "executed",
            "no_op_reason": "broker_order_pending_confirmation",
            "orders_pending": [
                {"symbol": "TQQQ", "side": "buy", "quantity": 3, "status": "PendingSubmit"}
            ],
            "target_vs_current": [{"symbol": "TQQQ", "delta_weight": 0.45}],
            "compact_supplemental_lines": ("⚠️ 订单仍待券商确认",),
        },
        signal_desc="entry",
        status_desc="risk on",
        status_icon="🚀",
        translator=build_translator("zh"),
        separator="━━━━━━━━━━━━━━━━━━",
        strategy_display_name="纳斯达克增长收益",
        extra_notification_lines=("🧩 插件：市场状态控制",),
    )

    assert notification.compact_text == (
        "🔔 【调仓指令】\n"
        "🧭 策略: 纳斯达克增长收益\n"
        "💰 总资产（策略净值）: $572.66\n"
        "💼 持仓\n"
        "- TQQQ: $240.54 / 3股\n"
        "⚠️ 订单仍待券商确认\n"
        "⏳ 买单待券商最终确认 1个标的: TQQQ 3"
    )


def test_strategy_dashboard_relabels_total_assets_when_margin_is_enabled():
    dashboard = _strategy_dashboard_text(
        {
            "cash_only_execution": False,
            "dashboard_text": (
                "📌 策略账户概览\n"
                "  - 总资产（策略标的+现金，不含融资额度）: $50,000.00\n"
                "  - 可用现金: $75,000.00"
            ),
        },
        translator=build_translator("zh"),
    )

    assert "总资产（策略净值）: $50,000.00" in dashboard
    assert "购买力: $75,000.00" in dashboard
    assert "不含融资额度" not in dashboard


def test_trade_notification_includes_abnormal_order_batch():
    notification = render_trade_notification(
        dashboard="dashboard",
        strategy_dashboard="dashboard",
        trade_logs=(),
        execution_summary={
            "mode": "paper",
            "execution_status": "executed",
            "orders_submitted": [],
            "orders_filled": [],
            "orders_partially_filled": [],
            "orders_skipped": [
                {
                    "symbol": "SOXL",
                    "side": "buy",
                    "quantity": 1,
                    "status": "Cancelled",
                    "reason": "Cancelled",
                },
            ],
            "target_vs_current": [],
        },
        signal_desc="signal",
        status_desc="status",
        status_icon="🐤",
        translator=_build_test_translator(),
        separator="---",
        strategy_display_name="SOXL/SOXX Semiconductor Trend Income",
        extra_notification_lines=(),
    )

    assert "failed_buy_batch details=SOXL 1 (order cancelled)" in notification.compact_text


def test_trade_notification_uses_deferred_batch_for_quantity_zero_skip():
    notification = render_trade_notification(
        dashboard="dashboard",
        strategy_dashboard="dashboard",
        trade_logs=(),
        execution_summary={
            "mode": "paper",
            "execution_status": "executed",
            "orders_submitted": [
                {"symbol": "SOXL", "side": "buy", "quantity": 6, "status": "Submitted"},
            ],
            "orders_filled": [],
            "orders_partially_filled": [],
            "orders_skipped": [
                {"symbol": "SOXX", "side": "sell", "reason": "quantity_zero"},
            ],
            "target_vs_current": [],
        },
        signal_desc="signal",
        status_desc="status",
        status_icon="🐤",
        translator=_build_test_translator(),
        separator="---",
        strategy_display_name="SOXL/SOXX Semiconductor Trend Income",
        extra_notification_lines=(),
    )

    assert "deferred_sell_batch details=SOXX (quantity_zero)" in notification.compact_text
    assert "failed_sell_batch" not in notification.compact_text


def test_run_strategy_core_writes_reconciliation_record_under_strategy_dir(tmp_path):
    class FakeIB:
        def isConnected(self):
            return True

        def disconnect(self):
            return None

    output_root = tmp_path / "tech_communication_pullback_enhancement" / "reconciliation"

    result = run_strategy_core(
        connect_ib=lambda: FakeIB(),
        get_current_portfolio=lambda _ib: ({}, {"equity": 1000.0, "buying_power": 500.0}),
        compute_signals=lambda _ib, _holdings: (
            None,
            "signal",
            False,
            "outside execution window",
            {
                "strategy_profile": "tech_communication_pullback_enhancement",
                "trade_date": "2026-04-01",
                "snapshot_as_of": "2026-03-31",
                "snapshot_guard_decision": "no_op",
                "no_op_reason": "outside_execution_window",
                "dry_run_only": True,
            },
        ),
        execute_rebalance=lambda *_args, **_kwargs: [],
        send_tg_message=lambda _message: None,
        translator=_build_test_translator(),
        separator="---",
        strategy_display_name="Tech/Communication Pullback Enhancement",
        reconciliation_output_path=output_root,
    )

    assert result.result == "OK - no-op"
    candidate_paths = [
        output_root,
        output_root / "2026-04-01" / "reconciliation.json",
    ]
    payload_path = next((path for path in candidate_paths if path.is_file()), None)
    assert payload_path is not None
    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    assert payload["no_op_reason"] == "outside_execution_window"


def test_no_target_preserves_independent_account_brake(tmp_path):
    class FakeIB:
        def isConnected(self):
            return True

        def disconnect(self):
            return None

    output_root = tmp_path / "tech_communication_pullback_enhancement" / "reconciliation"

    result = _run_with_synthetic_account_nlv(account_nlv=800.0,
        connect_ib=lambda: FakeIB(),
        get_current_portfolio=lambda _ib: ({}, {"equity": 800.0, "buying_power": 500.0}),
        compute_signals=lambda _ib, _holdings: (
            None,
            "signal",
            False,
            "outside execution window",
            {
                "peak_equity_usd": 1000.0,
                "realized_vol": float("nan"),
                "strategy_profile": "tech_communication_pullback_enhancement",
                "trade_date": "2026-04-01",
                "snapshot_as_of": "2026-03-31",
                "snapshot_guard_decision": "no_op",
                "no_op_reason": "outside_execution_window",
                "dry_run_only": True,
            },
        ),
        execute_rebalance=lambda *_args, **_kwargs: [],
        send_tg_message=lambda _message: None,
        translator=_build_test_translator(),
        separator="---",
        strategy_display_name="Tech/Communication Pullback Enhancement",
        reconciliation_output_path=output_root,
    )

    assert result.result == "Blocked - account_brake_source_or_submit_unavailable"
    assert result.signal_metadata["account_brake_observation"]["hard_brake_triggered"] is True
    assert "INVALID_REALIZED_VOL_FAIL_CLOSED" in result.signal_metadata["account_brake_observation"]["reason_codes"]
    candidate_paths = [
        output_root,
        output_root / "2026-04-01" / "reconciliation.json",
    ]
    payload_path = next((path for path in candidate_paths if path.is_file()), None)
    assert payload_path is not None
    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    assert payload["no_op_reason"] == "account_brake_source_or_submit_unavailable"



def test_run_strategy_core_prefers_structured_noop_status_in_zh(monkeypatch):
    from datetime import datetime, timezone
    from interactive_brokers_platform.notifications import unified_adapter as adapter
    from quant_platform_kit.notifications.unified_contract import NotificationEvent
    candidates = []
    monkeypatch.setattr(adapter, "event_for", lambda kind, **kwargs: NotificationEvent(
        kind, datetime.now(timezone.utc), platform_id="ibkr", opaque_account_uid="synthetic-account",
        target_id="synthetic-target", strategy_profile="synthetic-strategy", source_run_id="synthetic-run"))
    monkeypatch.setattr(adapter, "_checked_candidate", lambda fact, **kwargs: candidates.append(fact) or True)
    monkeypatch.setattr(adapter, "recover_incidents", lambda *args, **kwargs: None)
    observed = {"messages": []}

    class FakeIB:
        def isConnected(self):
            return True

        def disconnect(self):
            return None

    result = run_strategy_core(
        connect_ib=lambda: FakeIB(),
        get_current_portfolio=lambda _ib: ({}, {"equity": 1000.0, "buying_power": 500.0}),
        compute_signals=lambda _ib, _holdings: (
            None,
            "monthly snapshot cadence | waiting inside execution window",
            False,
            "no-op | reason=outside_monthly_execution_window",
            {
                "strategy_profile": "russell_top50_leader_rotation",
                "trade_date": "2026-04-22",
                "snapshot_as_of": "2026-04-16",
                "snapshot_guard_decision": "proceed",
                "no_op_reason": "outside_monthly_execution_window snapshot=2026-04-16 allowed=2026-04-17,2026-04-20,2026-04-21",
                "managed_symbols": ("AAPL", "MSFT", "BOXX"),
                "dry_run_only": True,
                "notification_context": {
                    "signal": {"code": "signal_monthly_snapshot_waiting", "params": {}},
                    "status": {
                        "code": "status_monthly_snapshot_waiting_window",
                        "params": {
                            "snapshot_as_of": "2026-04-16",
                            "allowed_dates": "2026-04-17, 2026-04-20, 2026-04-21",
                        },
                    },
                },
            },
        ),
        execute_rebalance=lambda *_args, **_kwargs: [],
        send_tg_message=lambda message: observed["messages"].append(message),
        translator=build_translator("zh"),
        separator="---",
        strategy_display_name="罗素 Top50 领涨轮动",
    )

    assert result.result == "OK - no-op"
    assert observed["messages"] == []
    assert len(candidates) == 1 and candidates[0]["event_kind"] == "routine_cycle"


@pytest.fixture
def claim_cycle(tmp_path, monkeypatch, strategy_module):
    # Rule A requires an explicit fake peak equal to NAV so the original order checks exercise a measured zero drawdown.
    submitted = []
    metadata = {
        "strategy_profile": "global_etf_rotation",
        "effective_date": "2026-04-01",
        "account_new_risk_snapshot": {
            "observation_status": "COMPLETE",
            "reconciliation_status": "VERIFIED",
            "circuit_breaker_state": "CLOSED",
        },
        "allocation": _weight_allocation({"VOO": 0.5}, risk_symbols=("VOO",)),
    }
    ib = with_synthetic_account_refresh(SimpleNamespace(
        isConnected=lambda: True, disconnect=lambda: None,
        openTrades=lambda: [], reqAllOpenOrders=lambda: [], fills=lambda: [],
        accountValues=lambda: [SimpleNamespace(tag="CashBalance", currency="USD", value="1000", account="DU00000003"),
                               SimpleNamespace(tag="SettledCash", currency="USD", value="1000", account="DU00000003")],
    ))
    config = IBKRRebalanceConfig(
        translator=_build_test_translator(), separator="---",
        strategy_profile="global_etf_rotation", execution_state_account_scope="PAPER",
        account_ids=("DU00000003",),
        reconciliation_output_path=tmp_path / "reconciliation.json",
        notify_no_trade_cycles=False,
    )
    store = ExecutionMarkerStore(local_dir=tmp_path / "markers")

    def submit(_ib, intent):
        submitted.append(intent)
        return SimpleNamespace(broker_order_id="synthetic-order", status="Submitted")

    def unexpected(*_args, **_kwargs):
        raise AssertionError("unexpected adapter operation")

    def execute_with_observed_claim(*args, **kwargs):
        state.claim_callback = kwargs.get("acquire_execution_claim")
        signal_metadata = dict(kwargs["signal_metadata"])
        targets = dict(signal_metadata["allocation"]["targets"])
        equity = float(args[3]["equity"])
        signal_metadata["risk_gate"] = "APPROVE"
        signal_metadata["risk_flags"] = ("risk_gate:passed",)
        signal_metadata["risk_authority"] = {
            "strategy_profile": kwargs["strategy_profile"],
            "account_ids": tuple(kwargs.get("account_ids") or ()),
            "trade_date": signal_metadata.get("trade_date"),
            "signal_date": signal_metadata.get("signal_date"),
            "effective_date": signal_metadata.get("effective_date"),
            "snapshot_as_of": signal_metadata.get("snapshot_as_of"),
            "portfolio_equity": equity,
            "targets": targets,
            "max_target_values": {symbol: weight * equity for symbol, weight in targets.items()},
        }
        kwargs["signal_metadata"] = signal_metadata
        if not kwargs.get("dry_run_only", False) and not state.use_runner_session:
            # Isolate the old claim fault from the new account grant prerequisite.
            # The persistent_runner tests below instead use the actual main gate.
            session, submit_fn, receipt = synthetic_account_submission(
                lambda ib, intent: state.adapters.submit_order_intent_fn(ib, intent),
                local_dir=tmp_path / "claim-test-journal", metadata=signal_metadata,
                profile=kwargs["strategy_profile"], account_id="DU00000003",
                receipt=kwargs.get("runtime_release_receipt"),
            )
            kwargs["account_execution_session"] = session
            kwargs["runtime_release_receipt"] = receipt
            kwargs["submit_order_intent"] = submit_fn
        return execute_rebalance(*args, execution_lock_dir=tmp_path / "locks", **kwargs)

    adapters = build_runtime_broker_adapters(
        host_resolver=unexpected, ib_port=4002, ib_client_id=1,
        connect_timeout_seconds=1, connect_attempts=1, connect_retry_delay_seconds=0,
        client_id_retry_offset=1, ensure_event_loop_fn=unexpected, connect_ib_fn=unexpected,
        fetch_portfolio_snapshot_fn=unexpected,
        fetch_quote_snapshots_fn=lambda _ib, symbols: {
            symbol: SimpleNamespace(last_price=100.0) for symbol in symbols
        },
        submit_order_intent_fn=submit, application_get_market_prices_fn=unexpected,
        application_check_order_submitted_fn=unexpected,
        application_execute_rebalance_fn=execute_with_observed_claim,
        execute_paper_liquidation_fn=unexpected,
        translator=_build_test_translator(), strategy_profile="global_etf_rotation",
        account_group="synthetic-paper", service_name=None, account_ids=("DU00000003",),
        dry_run_only=False, cash_reserve_ratio=0.0, cash_reserve_floor_usd=0.0,
        rebalance_threshold_ratio=0.02, limit_buy_premium=1.0,
        quantity_step=1.0, min_order_notional=10.0,
        safe_haven_cash_substitute_threshold_usd=0.0, sell_settle_delay_sec=0,
        separator="---", strategy_display_name="Synthetic", sleep_fn=unexpected,
    )
    state = SimpleNamespace(
        submitted=submitted, metadata=metadata, store=store, config=config,
        adapters=adapters, positions={}, target_weights={"VOO": 0.5},
        use_runner_session=False,
    )
    monkeypatch.setattr(strategy_module, "build_broker_adapters", lambda **_kwargs: state.adapters)

    def run(**overrides):
        return _run_with_synthetic_account_nlv(account_nlv=1000.0,
            connect_ib=lambda: ib,
            get_current_portfolio=lambda _ib: (state.positions, {"peak_equity_usd": 1000.0, "equity": 1000.0, "buying_power": 1000.0}),
            compute_signals=lambda *_args: (state.target_weights, "synthetic", False, "", state.metadata),
            execute_rebalance=strategy_module.execute_rebalance,
            send_tg_message=lambda _message: None,
            config=replace(state.config, **overrides),
        )

    state.run = run
    state.ib = ib
    return state


@pytest.mark.parametrize("case", ["default", "disabled", "no_store", "empty_key", "false", "exception"])
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_cycle_requires_claim_before_actual_submit(claim_cycle, case, side):
    # Rule A requires measured peak evidence; peak = NAV gives zero drawdown and preserves this order invariant.
    state = claim_cycle
    if side == "sell":
        state.positions = {"VOO": {"quantity": 5, "avg_cost": 100.0}}
        state.metadata["allocation"] = _weight_allocation({"VOO": 0.0}, risk_symbols=("VOO",))
    overrides = {}
    if case != "default":
        overrides = {"execution_dedup_enabled": True, "execution_state_store": state.store}
    if case == "disabled":
        overrides["execution_dedup_enabled"] = False
    elif case == "no_store":
        overrides["execution_state_store"] = None
    elif case == "empty_key":
        state.metadata.pop("effective_date")
    elif case in {"false", "exception"}:
        store = Mock(spec=("has_marker", "claim_marker", "record_marker", "read_marker"))
        store.has_marker.return_value = False
        # First claim_marker is account-owner fence; second is execution claim.
        store.claim_marker.side_effect = [
            True,
            False if case == "false" else RuntimeError("synthetic failure"),
            True,
        ]
        overrides["execution_state_store"] = store
    error = None
    try:
        state.run(**overrides)
    except RuntimeError as exc:
        error = exc
    assert state.submitted == []
    assert error is not None and "execution claim" in str(error)
    if case in {"false", "exception"}:
        # A caller catching the first failure must not reclaim on its next intent.
        assert state.claim_callback() is False
        assert state.claim_callback() is False
        assert store.claim_marker.call_count == 2
        store.record_marker.assert_not_called()


def test_cycle_success_claim_precedes_one_submit_and_blocks_repeat(claim_cycle):
    # Rule A requires measured peak evidence; peak = NAV gives zero drawdown and preserves this order invariant.
    state = claim_cycle
    from interactive_brokers_platform.application.rebalance_service import _build_execution_marker_key

    config = replace(state.config, execution_dedup_enabled=True)
    key = _build_execution_marker_key(config=config, signal_metadata=state.metadata)
    submit = state.adapters.submit_order_intent_fn

    def checked_submit(ib, intent):
        assert state.store.has_marker(key)
        return submit(ib, intent)

    state.adapters = replace(state.adapters, submit_order_intent_fn=checked_submit)
    result = state.run(execution_dedup_enabled=True, execution_state_store=state.store)
    assert len(state.submitted) == 1, result.execution_summary.get("no_op_reason")
    state.run(execution_dedup_enabled=True, execution_state_store=state.store)
    assert len(state.submitted) == 1
    assert (state.submitted[0].symbol, state.submitted[0].side, state.submitted[0].quantity) == ("VOO", "buy", 5)


def test_cycle_unknown_submission_retains_claim_after_store_reopen(claim_cycle):
    # Rule A requires measured peak evidence; peak = NAV gives zero drawdown and preserves this order invariant.
    state = claim_cycle

    def accepted_then_timeout(_ib, intent):
        state.submitted.append(intent)
        raise TimeoutError("synthetic uncertain submission")

    state.adapters = replace(state.adapters, submit_order_intent_fn=accepted_then_timeout)
    with pytest.raises(TimeoutError):
        state.run(execution_dedup_enabled=True, execution_state_store=state.store)
    reopened = ExecutionMarkerStore(local_dir=state.store.local_dir)
    result = state.run(execution_dedup_enabled=True, execution_state_store=reopened)
    assert result.execution_summary["no_op_reason"] == "execution_already_recorded"
    assert len(state.submitted) == 1


def test_cycle_distinct_orders_share_one_successful_claim(claim_cycle):
    # Rule A requires measured peak evidence; peak = NAV gives zero drawdown and preserves this order invariant.
    state = claim_cycle
    state.metadata["allocation"] = _weight_allocation(
        {"VOO": 0.3, "SPY": 0.3}, risk_symbols=("VOO", "SPY"),
    )
    store = Mock(spec=("has_marker", "claim_marker", "record_marker"), wraps=state.store)
    state.run(execution_dedup_enabled=True, execution_state_store=store)
    assert {intent.symbol for intent in state.submitted} == {"VOO", "SPY"}
    assert len(state.submitted) == 2
    assert store.claim_marker.call_count == 2


@pytest.mark.parametrize("case", ["dry_run", "empty_plan", "no_signal", "admission_rejected"])
def test_cycle_non_submission_paths_do_not_claim(claim_cycle, case):
    # Rule A requires measured peak evidence; peak = NAV gives zero drawdown and preserves this order invariant.
    state = claim_cycle
    store = Mock(spec=("has_marker", "claim_marker", "record_marker", "read_marker"))
    store.has_marker.return_value = False
    store.claim_marker.side_effect = RuntimeError("claim must not run")
    if case == "dry_run":
        state.config = replace(state.config, dry_run_only=True)
        state.adapters = replace(state.adapters, dry_run_only=True)
    elif case == "empty_plan":
        state.metadata["allocation"] = _weight_allocation({"VOO": 0.0}, risk_symbols=("VOO",))
    elif case == "no_signal":
        state.target_weights = None
    else:
        state.adapters = replace(state.adapters, paper_execution_admission_enabled=True)
    result = state.run(execution_dedup_enabled=True, execution_state_store=store)
    assert state.submitted == []
    store.claim_marker.assert_not_called()
    if case == "dry_run":
        assert result.execution_summary["orders_submitted"][0]["status"] == "dry_run"
    elif case == "admission_rejected":
        assert result.execution_summary["execution_status"] == "blocked"


def test_reconciliation_unknown_target_without_summary_is_noop():
    record = build_reconciliation_record(
        strategy_profile="soxl_soxx_trend_income",
        mode="live",
        trade_date="2026-09-17",
        snapshot_as_of=None,
        signal_metadata={},
        target_weights=None,
        execution_summary=None,
    )
    assert record["execution_status"] == "no_op"
    assert record["no_op_reason"] is None



def test_runtime_cycle_notification_is_quiet_for_success_but_keeps_attention():
    from types import SimpleNamespace
    from interactive_brokers_platform.application.rebalance_service import _should_publish_execution_notification

    config = SimpleNamespace(dry_run_only=False, notify_no_trade_cycles=False, notification_attention_reason_codes=())
    healthy = {"execution_status": "no_op", "orders_submitted": []}
    assert not _should_publish_execution_notification(config=config, signal_metadata={}, execution_summary=healthy, trade_logs=[])
    for change in (
        {"execution_status": "blocked", "no_op_reason": "submit_failed:AAA:Rejected"},
        {"execution_status": "pending_reconciliation"},
        {"execution_status": "unknown"},
        {"account_new_risk_buy_blocked": True},
        {"small_account_buy_blocked": True},
        {"persistence_error": "synthetic_error"},
        {"report_persistence_error": "synthetic_error"},
        {"notification_error": "synthetic_error"},
    ):
        summary = {**healthy, **change}
        before = json.loads(json.dumps(summary))
        assert _should_publish_execution_notification(config=config, signal_metadata={}, execution_summary=summary, trade_logs=[])
        assert summary == before
    for orders in ("orders_submitted", "orders_pending", "orders_filled", "option_orders_submitted"):
        assert _should_publish_execution_notification(
            config=config, signal_metadata={}, execution_summary={**healthy, orders: [{"symbol": "AAA"}]}, trade_logs=[],
        )
    assert _should_publish_execution_notification(
        config=config, signal_metadata={"fail_reason": "source_stale"}, execution_summary=healthy, trade_logs=[],
    )
    config.notification_attention_reason_codes = ("strategy_plugin_error",)
    assert _should_publish_execution_notification(config=config, signal_metadata={}, execution_summary=healthy, trade_logs=[])


def test_successful_dry_run_orders_are_not_real_trade_notifications():
    from types import SimpleNamespace
    from interactive_brokers_platform.application.rebalance_service import _should_publish_execution_notification

    config = SimpleNamespace(dry_run_only=True, notify_no_trade_cycles=False, notification_attention_reason_codes=())
    assert not _should_publish_execution_notification(
        config=config, signal_metadata={}, execution_summary={"execution_status": "executed", "orders_submitted": [{"status": "dry_run"}]}, trade_logs=["preview"],
    )
    assert _should_publish_execution_notification(
        config=config, signal_metadata={}, execution_summary={"execution_status": "blocked", "no_op_reason": "account_new_risk_gate"}, trade_logs=[],
    )


@pytest.fixture
def persistent_runner(claim_cycle, strategy_module, monkeypatch):
    state = claim_cycle
    monkeypatch.setattr(state.ib, "qualifyContracts", lambda contract: [contract], raising=False)
    state.use_runner_session = True
    receipt = {"attestation_state": "self_attested", "release_id": "synthetic-release",
               "strategy_release": {"strategy_revision": "a" * 40}}
    state.status = "Submitted"
    state.config = replace(state.config, execution_state_store=state.store, execution_dedup_enabled=True,
                           runtime_release_receipt=receipt)

    def fake_venue(_ib, intent, **_kwargs):
        state.submitted.append(intent)
        return SimpleNamespace(broker_order_id=str(len(state.submitted)), status=state.status,
                               filled_quantity=0, average_fill_price=0)

    monkeypatch.setattr(strategy_module, "submit_order_intent", fake_venue)
    state.adapters = replace(state.adapters, account_ids=("DU00000003",), runtime_release_receipt=receipt,
                             submit_order_intent_fn=strategy_module.submit_market_order_intent)
    return state


def test_persistent_runner_first_ack_and_new_healthy_intent(persistent_runner):
    # Rule A requires measured peak evidence; peak = NAV gives zero drawdown and preserves this order invariant.
    state = persistent_runner
    first = state.run()
    assert first.execution_summary["orders_pending"]
    assert len(state.submitted) == 1
    state.metadata.update(effective_date="2026-04-02", trade_date="2026-04-02",
                          snapshot_as_of="2026-04-02T14:00:00Z")
    state.run()
    assert len(state.submitted) == 2
    from quant_platform_kit.common import execution_state as contract
    session = contract.AccountSubmissionSession(state.store, broker="ibkr", account_id="DU00000003",
        owner_id="global_etf_rotation", profile="global_etf_rotation",
        intent_id="c"*64, release_id="b"*64)
    assert {a["certainty"] for a in session.read_state()["attempts"].values()} == {"KNOWN_PENDING"}


def test_persistent_runner_unknown_new_date_target_snapshot_and_healthy_injection_still_blocks(persistent_runner):
    # Rule A requires measured peak evidence; peak = NAV gives zero drawdown and preserves this order invariant.
    state = persistent_runner
    state.status = "Unknown"
    first = state.run()
    assert first.execution_summary["outcome_unknown"] is True
    state.metadata.update(effective_date="2026-04-02", snapshot_as_of="2026-04-02T14:00:00Z")
    state.metadata["allocation"] = _weight_allocation({"VOO": 0.75}, risk_symbols=("VOO",))
    state.target_weights = {"VOO": 0.75}
    with pytest.raises(RuntimeError, match="unresolved"):
        state.run(execution_state_store=ExecutionMarkerStore(local_dir=state.store.local_dir))
    assert len(state.submitted) == 1


def test_persistent_runner_old_qpk_contract_and_dry_run_do_not_submit(persistent_runner, monkeypatch):
    from quant_platform_kit.common import execution_state as contract
    state = persistent_runner
    monkeypatch.delattr(contract, "AccountSubmissionSession", raising=False)
    with pytest.raises(RuntimeError, match="session|contract"):
        state.run()
    assert state.submitted == []
    assert not list((state.store.local_dir / "account_submissions").rglob("*.json"))


def test_persistent_runner_no_order_zero_new_registration(persistent_runner):
    state = persistent_runner
    state.target_weights = {"VOO": 0.0}
    state.metadata["allocation"] = _weight_allocation({"VOO": 0.0}, risk_symbols=("VOO",))
    state.run()
    assert state.submitted == []
    assert not list(state.store.local_dir.rglob("*.json"))


def test_account_brake_reduction_uses_journal_grant_and_guarded_wrapper():
    from unittest.mock import MagicMock
    from interactive_brokers_platform.application.rebalance_service import execute_account_brake_reduction
    from quant_platform_kit.common.execution_state import AccountSubmissionSession
    from quant_platform_kit.common.models import OrderIntent
    session = MagicMock(spec=AccountSubmissionSession)
    session.account_id = "synthetic"
    session.read_state.return_value = {"equity_observation": {"open_orders_complete": True, "open_orders_empty": True, "positions": {"VOO": 2}}}
    session.reserve_reduction.return_value = object()
    calls = []
    def submit(ib, intent, **kwargs):
        calls.append((intent, kwargs))
        return "accepted"
    result = execute_account_brake_reduction(object(), admission=object(), session=session, order_intent_cls=OrderIntent, submit_order_intent=submit)
    assert result == "accepted"
    assert calls[0][0].side == "sell" and calls[0][0].quantity == 2
    assert calls[0][1]["execution_grant"] is session.reserve_reduction.return_value
    assert calls[0][1]["reduction_position"] == 2


def test_no_target_brake_through_real_session_and_guarded_wrapper(tmp_path, monkeypatch, strategy_module_factory):
    monkeypatch.setenv("PORTFOLIO_LOSS_STOPLOSS_ENABLED", "true")
    import pytest
    platform = strategy_module_factory()
    monkeypatch.setitem(sys.modules, "pandas_market_calendars", pandas_market_calendars)
    from types import SimpleNamespace
    from quant_platform_kit.common.account_domain import account_domain_key
    from quant_platform_kit.common.account_identity import BrokerAccountIdentity
    from quant_platform_kit.common.execution_state import AccountSubmissionError, AccountSubmissionSession, ExecutionMarkerStore, submission_release_digest
    from interactive_brokers_platform.application.runtime_dependencies import IBKRRebalanceConfig
    from quant_platform_kit.common.models import OrderIntent
    from interactive_brokers_platform.application.ibkr_order_execution import submit_order_intent as guarded_submit

    domain = {"identity": {"environment": "LIVE", "platform_id": "ibkr", "server": "test", "account_id_fingerprint": "sha256:" + "1" * 64, "lifecycle_id": "one"},
              "policy": {"capital_kind": "OWN_REAL", "product": "BROKERAGE", "phase": "LIVE", "account_type": "CASH", "style": "INTRADAY", "preference": "CAPITAL_PRESERVATION", "currency": "USD", "source": "synthetic", "effective_at": "2026-10-01T00:00:00Z", "valid_until": "2026-11-01T00:00:00Z", "version": "one"}}
    identity = BrokerAccountIdentity(platform_id="ibkr", account_types=("CASH",), account_modes=("LIVE",), account_id_fingerprint="sha256:" + "1" * 64)
    receipt = {"attestation_state": "self_attested", "release_id": "synthetic", "strategy_release": {"revision": "synthetic"}}
    config = IBKRRebalanceConfig(translator=_build_test_translator(), separator="---", reconciliation_output_path=tmp_path / "reconciliation", strategy_profile="synthetic", execution_mode="live", account_ids=("U00000001",), runtime_release_receipt=receipt, notify_no_trade_cycles=False)
    session = AccountSubmissionSession(ExecutionMarkerStore(local_dir=tmp_path / "journal"), broker="ibkr", account_id="U00000001", owner_id="owner", profile="synthetic", intent_id="a" * 64, release_id=submission_release_digest(receipt), account_domain=domain, observed_account_id="U00000001", broker_identity=identity, observed_at="2026-10-30T02:00:00Z", decision_at="2026-10-30T02:00:00Z", clock=lambda: "2026-10-30T02:00:00Z", observed_environment="LIVE", observed_server="test", observed_currency="USD", observed_lifecycle_id="one")
    dummy = OrderIntent(symbol="VOO", side="sell", quantity=2, account_id="U00000001")
    with pytest.raises(AccountSubmissionError, match="risk reservation required"):
        session.reserve(dummy)
    snapshot = {"balance": 9500, "equity": 9500, "cash": 1000, "currency": "USD", "valuation_at": "2026-10-30T00:00:00Z", "source_digest": "sha256:" + "2" * 64, "complete": True, "position_risk": 0, "position_3x_exposure": 0, "account_domain_key": account_domain_key(domain), "account_id": "U00000001", "valid_until": "2026-10-30T04:00:00Z", "pending_3x_exposure": 0, "open_orders_complete": True, "positions": {"VOO": 2}, "open_orders_empty": True}
    session.record_account_equity(snapshot=snapshot, cash_flow=0, baseline_confirmed=True)
    session.record_account_equity(snapshot={**snapshot, "equity": 8000, "valuation_at": "2026-10-30T01:00:00Z"}, cash_flow=0)
    submitted = []
    monkeypatch.setattr("interactive_brokers_platform.application.ibkr_order_execution._submit_order_intent", lambda _ib, intent, **kwargs: submitted.append(intent) or SimpleNamespace(status="Submitted", broker_order_id="synthetic", filled_quantity=0, average_fill_price=0))
    monkeypatch.setattr(platform, "submit_order_intent", guarded_submit)
    class FakeIB:
        def isConnected(self): return True
        def disconnect(self): return None
    messages = []
    monkeypatch.delenv("IBKR_UNIFIED_NOTIFICATION_ENABLED", raising=False)
    result = _run_with_synthetic_account_nlv(account_nlv=8000.0, config=config, connect_ib=lambda: FakeIB(), get_current_portfolio=lambda _ib: ({"VOO": {"quantity": 2}}, {"equity": 8000, "buying_power": 0}), compute_signals=lambda _ib, _holdings: (None, "signal", False, "no target", {"strategy_profile": "synthetic", "peak_equity_usd": 9500, "realized_vol": float("nan")}), execute_rebalance=lambda *_a, **_kw: [], send_tg_message=messages.append, translator=_build_test_translator(), separator="---", reconciliation_output_path=tmp_path / "reconciliation", account_brake_session=session, account_brake_submit=platform.submit_market_order_intent, account_brake_order_intent_cls=OrderIntent)
    assert result.signal_metadata["account_brake_observation"]["hard_brake_triggered"]
    assert len(submitted) == 1 and submitted[0].side == "sell" and submitted[0].quantity == 2
    assert messages and "strategy rebalance decision unavailable" in messages[0]
    assert "no trades" not in messages[0]
    assert next(iter(session.read_state()["attempts"].values()))["certainty"] == "KNOWN_PENDING"


@pytest.mark.parametrize("status,expected_status", [
    ("Submitted", "Submitted"), ("PendingSubmit", "PendingSubmit"),
    ("broker_status_unrecognized", "unknown"), ("", "unknown"),
])
@pytest.mark.parametrize("dry_run", [False, True])
def test_brake_order_details_unavailable_do_not_report_zero(
    strategy_module_factory, status, expected_status, dry_run
):
    platform = strategy_module_factory()
    metadata = {"account_brake_observation": {"hard_brake_triggered": True, "submission_status": status}}
    record = build_reconciliation_record(
        strategy_profile="synthetic", mode="live", trade_date=None, snapshot_as_of=None,
        signal_metadata=metadata, target_weights=None, execution_summary=None,
    )
    cycle = SimpleNamespace(result="synthetic", signal_metadata=metadata, account_facts={})
    summary = platform._build_cycle_report_summary(cycle, {}, record, dry_run=dry_run)
    assert summary["orders_submitted_count"] is None
    assert summary["account_brake_submission_status"] == expected_status
    assert summary["orders_submitted_coverage"] == "strategy_only_account_brake_details_unavailable"
    assert record["orders_submitted"] == []
    assert record["orders_submitted_coverage"] == summary["orders_submitted_coverage"]
    if dry_run:
        assert summary["orders_previewed_count"] is None
        assert summary["dry_run_order_preview_available"] is None
        assert platform._build_notification_delivery_log_for_report(
            platform="ibkr", strategy_profile="synthetic", run_id="synthetic", dry_run=True,
            orders_previewed_count=None, delivery_events=[{"delivery_status": "sent"}],
        ) == {}


@pytest.mark.parametrize("status,orders", [("no_position", []), (None, []), (None, [{"status": "Submitted"}])])
def test_report_preserves_known_strategy_order_counts(strategy_module_factory, status, orders):
    platform = strategy_module_factory()
    metadata = {"account_brake_observation": {"submission_status": status}} if status else {}
    cycle = SimpleNamespace(result="synthetic", signal_metadata=metadata, account_facts={})
    summary = platform._build_cycle_report_summary(cycle, {"orders_submitted": orders}, {}, dry_run=False)
    assert summary["orders_submitted_count"] == len(orders)
    assert "orders_submitted_coverage" not in summary


def test_cycle_report_summary_preserves_fuse_observe_telemetry(strategy_module_factory):
    platform = strategy_module_factory()
    cycle = SimpleNamespace(result="synthetic", signal_metadata={}, account_facts={})
    summary = platform._build_cycle_report_summary(
        cycle,
        {
            "orders_submitted": [],
            "fuse_readback_effective_mode": "observe",
            "fuse_readback_would_block": True,
            "fuse_readback_reason_codes": ["FUSE_READBACK_STALE_FAIL_CLOSED"],
            "fuse_readback_observe_window_expired": False,
        },
        {},
        dry_run=True,
    )
    assert summary["fuse_readback_effective_mode"] == "observe"
    assert summary["fuse_readback_would_block"] is True
    assert summary["fuse_readback_reason_codes"] == ["FUSE_READBACK_STALE_FAIL_CLOSED"]

