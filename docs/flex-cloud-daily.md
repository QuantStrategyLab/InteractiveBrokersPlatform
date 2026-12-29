# Daily Flex collection

The [Flex image](../containers/flex-daily/Dockerfile) runs
`python -m interactive_brokers_platform.application.flex_daily` separately
from the trading service. It has two commands. Both use the private bucket
selected by `FLEX_BUCKET`. Neither needs an IB Gateway session.

## Pull

`pull` reads `state/config.json` and the mounted Flex token. It stops unless
the configuration explicitly records `ip_restriction` as `none`. Resolve
configuration and access failures before resuming collection.

A lease protects collection. The runner plans up to 30 windows and polls
pending requests using the original reference. It saves immutable XML under
`raw/` and projections under `derived/` before updating `state/coverage.json`.
Read `status/latest.json` for gaps, missing fields and reconciliation issues.

A blocked run returns 2. A run that planned windows but fetched no reports
returns 3. Forward collection also returns 3 if validation is due and fails.
A successful run can still have gaps. Forward validation leaves the
reconciliation status `UNRECONCILED`.

## Watch and release

`watch` reads the private Telegram destination from
`status/notification-config.json` and uses a separate mounted token.
It checks for missed runs, delayed coverage, reconciliation differences
and token expiry. Keep reports and raw responses out of notifications.

[Flex collection release](../.github/workflows/release-flex-job.yml)
delegates verification, deployment and rollback to the shared job workflow.
Verification is the default. The [offline tests](../tests/test_flex_daily_cloud.py)
exercise collection and notification handling with synthetic data.
