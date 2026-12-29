# Notification marker checks

[Cloud Run sync](../.github/workflows/sync-cloud-run-env.yml) exposes
`notification_marker_mode`. It defaults to `disabled`. The isolated modes
require a manual dispatch on main. Leave deployment, traffic, environment
and scheduler changes off.

- `binding-read` checks the protected business binding. The private row
  stays on the runner.
- `binding-prepare` checks the proposed binding against the selected source
  and service through [the notification deployment helper](../scripts/deploy_notification_only.py).
- `execute-probe` requires separate `approve_marker_probe` approval. It
  creates a retained job and exercises conditional writes on a synthetic
  storage object.
- `probe-readback` checks existing evidence after an uncertain result.
- `probe-validate-only` validates the request without running the probe.

[The marker checker](../scripts/notification_marker_check.py) checks dispatch
identity and source revision. An uncertain create requires readback. Never
repeat a write to guess the outcome or use a trading marker for this check.
