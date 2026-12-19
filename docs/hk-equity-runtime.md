# IBKR HK Equity Runtime Integration

## Scope

Within QuantStrategyLab, `InteractiveBrokersPlatform` and `LongBridgePlatform` support Hong Kong equity (`SEHK` / `HKD`) execution. `CharlesSchwabPlatform` and `FirstradePlatform` remain US-equity only. IBKR HK live execution requires HK trading and market-data permissions on the broker account.

## Runtime architecture

Strategy rules stay in `HkEquityStrategies` and snapshot artifacts in `HkEquitySnapshotPipelines`. This repository provides only the broker execution layer:

- Non-snapshot `hk_equity` profiles consume platform `market_history` directly (`hk_global_etf_tactical_rotation` is `runtime_enabled` and platform-selectable).
- Snapshot scaffold and research-only profiles (`hk_blue_chip_leader_rotation`, `hk_index_mean_reversion`, `hk_etf_regime_rotation`) stay in the strategy/snapshot repos and are excluded from `scripts/print_strategy_profile_status.py`.
- Cloud Run selects the active profile via `RUNTIME_TARGET_JSON` and derives SEHK/HKD contract parameters, HKD portfolio accounting, `XHKG` session calendar, and structured log context from the market scope.

## Environment settings

| Variable | Default | HK value | Notes |
| --- | --- | --- | --- |
| `ACCOUNT_GROUP` | Required | e.g. `hk-live` | Groups containing `hk` infer HK defaults. |
| `IBKR_MARKET` | Inferred (`US`) | `HK` | Explicit market override (takes precedence over `ACCOUNT_GROUP`). |
| `IBKR_MARKET_CALENDAR` | `NYSE` / `XHKG` | `XHKG` | Session calendar. |
| `IBKR_MARKET_TIMEZONE` | `America/New_York` / `Asia/Hong_Kong` | `Asia/Hong_Kong` | Market timezone. |
| `IBKR_MARKET_EXCHANGE` | `SMART` / `SEHK` | `SEHK` | Equity contract exchange. |
| `IBKR_MARKET_CURRENCY` | `USD` / `HKD` | `HKD` | Contract currency and NetLiquidation/AvailableFunds filter. |
| `IBKR_MARKET_DATA_SYMBOL_SUFFIX` | empty / `.HK` | `.HK` | Fallback quote suffix only; IBKR contracts omit the suffix. |

## Dry-run plan and Cloud Run deployment

Generate a read-only HK dry-run plan locally before modifying any Cloud Run environment:

```bash
python scripts/print_strategy_switch_env_plan.py \
  --profile hk_global_etf_tactical_rotation \
  --dry-run-only \
  --deployment-selector hk-verify \
  --account-scope hk-verify \
  --account-group hk-verify \
  --service-name interactive-brokers-hk-verify-service \
  --json
```

Deploy or sync an isolated HK dry-run service via `sync-cloud-run-env.yml` (`target=hk-verify`, keeping `approve_traffic_shift=false` and `approve_scheduler_sync=false` until verified). Ensure the target Cloud Run service is dedicated to HK, the protected Secret Manager account group binds only the intended HK account, and the deploy service account stays separate from broker credentials.

## Order, portfolio, and operational notes

- Equity orders use `Stock(symbol, IBKR_MARKET_EXCHANGE, IBKR_MARKET_CURRENCY)` (`SEHK` / `HKD`).
- Portfolio snapshots aggregate `NetLiquidation` and `AvailableFunds` in the configured currency (`HKD`).
- Verify `XHKG` calendar support in the installed `pandas_market_calendars` version and validate live HK quotes, spreads, and lot sizes before any live rollout.
