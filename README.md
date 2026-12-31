# InteractiveBrokersPlatform

## What this is

This repository connects one software-managed portfolio to Interactive Brokers.
It reads broker facts, enforces execution controls, reconciles orders and
supplies the daily digest. Cloud schedulers drive trading. The web console
and Telegram show portfolio status.

The portfolio has three parts.

- **Core** uses frozen monthly fund allocation rules called V2 in code.
- **Intraday** uses ordinary leveraged ETFs to go long or short the Nasdaq 100.
  It has a fixed small share and closes its positions each evening.
- **Trend** holds one trend-following fund at a fixed small share.

Each part can be off, in shadow (records only), on paper (the broker's
practice account) or live. A deterministic gate decides whether execution
is allowed. AI review is advisory.

## Architecture and repository layout

QuantPlatformKit supplies shared contracts. QuantStrategies owns strategy
logic. QuantResearch produces research and shadow records.
QuantRuntimeSettings supplies settings and the console. IBKRGatewayManager
manages the Gateway.

Under [src/interactive_brokers_platform](src/interactive_brokers_platform/),
`main.py` exposes the Flask app. `http_routes.py` registers HTTP handlers.
`application/` contains broker adapters, execution and reconciliation.
`entrypoints/` includes the V2 pilot routes. `notifications/` builds alerts
and digest records. [Scripts](scripts/) support deployment and reporting.

Older per-strategy services still report balances and positions daily.
Their strategy schedules are paused. Keep deployment, settings sync and
read-only reporting available independently of trading.

## Quick start

Use Python 3.12, Git and uv. From the repository root, install the locked
dependencies and run the service startup check with synthetic settings.

```bash
uv sync --frozen --extra test
uv run --no-sync python scripts/validate_cloud_run_startup.py
```

The check imports the app and verifies route registration without a broker
connection. To serve it locally, use an isolated shell without credentials,
cloud configuration or a running Gateway.

```bash
export ACCOUNT_GROUP=demo
export IB_ACCOUNT_GROUP_CONFIG_JSON='{"groups":{"demo":{"ib_gateway_instance_name":"127.0.0.1","ib_gateway_mode":"paper","ib_client_id":1,"account_ids":["DU000000"]}}}'
export RUNTIME_TARGET_JSON='{"platform_id":"ibkr","strategy_profile":"global_etf_rotation","dry_run_only":true,"execution_mode":"paper","account_scope":"demo"}'
export IBKR_DRY_RUN_ONLY=true RUNTIME_TARGET_ENABLED=false
uv run --no-sync gunicorn --bind 127.0.0.1:8080 interactive_brokers_platform.main:app
```

Use `GET /health` to check the process. A dry run can still read broker
data. Keep the synthetic setup separate from every deployed target.

## Configuration and status checks

Protected configuration binds the account group, Gateway, runtime target
and release. `sync-cloud-run-env.yml` handles Cloud Run configuration.
`env-sync-drift-check.yml` checks for drift. The runtime guard and execution
report heartbeat monitor services and reports.

The app exposes separate V2 paper routes. Pilot routes such as
`POST /v2-pilot-paper` and `POST /v2-pilot-live` depend on the service binding
and enable flags. The live route also requires a valid stop object URI.
Preserve the stop, pause, monitor and snapshot paths.

Use `interactive_brokers_platform.entrypoints.pilot_app:app` as the Gunicorn
entry point for a dedicated pilot service. It exposes only the pilot routes
allowed by the service binding and enable flags.

## What this is not allowed to do

Never bypass a risk gate, loss limit, execution claim or one-time marker.
Reconcile unknown outcomes before any further action. Never infer a fill
from a submission or retry an ambiguous order. Never reuse a production
Gateway session, switch, strategy version or order marker for research.

## Tests and contributing

```bash
bash tests/test_sync_cloud_run_env_workflow.sh
uv run --no-sync ruff check --exclude external .
PYTHONPATH=. PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 uv run --no-sync python -m pytest -q tests
uv run --no-sync python scripts/check_qpk_pin_consistency.py --from-qsl
```

CI runs the pinned digest consumer and isolated TQQQ research tests separately.
See the [documentation](docs/README.md) and [contribution guide](CONTRIBUTING.md).

## Security

Keep account data, credentials, resource names and order records private.
Follow the [security policy](SECURITY.md) to report a problem.

## License

[MIT](LICENSE)
