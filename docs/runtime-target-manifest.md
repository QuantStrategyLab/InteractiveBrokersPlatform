# InteractiveBrokersPlatform runtime-target manifest

## Scope

`config/runtime_targets.manifest.json` is a public **synthetic example** showing the JSON schema contract for 4 live targets and 1 shadow target. All service names and account-group names in this file are placeholders.

This file is **not** the source of truth for production enablement or account mappings. Production targets live in protected `CLOUD_RUN_SERVICE_TARGETS_JSON`, and live state is always read back from Cloud Run (`RUNTIME_TARGET_ENABLED`), Secret Manager, and Cloud Scheduler.

## Field contract

Top-level fields: `schema_version` (`1`), `platform_id` (`"ibkr"`), and `targets` (non-empty array).

Required per-target fields: `id`, `label`, `service` (unique Cloud Run service name), `region`, `account_group` (public group name, never raw `account_ids`), `strategy_profile`, `execution_mode` (`live` | `paper` | `shadow`), `lifecycle_role` (must match `execution_mode`), `include_lifecycle`, and `include_reconciliation` (`true` for `live` targets only). Optional fields: `enabled` (default `false`) and `description`.

Validation rejects duplicate `id`/`service`/`account_group`, unknown fields, raw `account_ids`, Gateway hosts/ports/instances, `ib_client_id`, tokens, continuity fingerprints, and opaque secret strings.

## Synthetic examples (4 live + 1 shadow)

All five example targets set `enabled: false`; they do not override protected Environment or Cloud Run state and grant no trading authority.

| id | service | account_group | execution_mode | include_lifecycle | include_reconciliation |
| --- | --- | --- | --- | --- | --- |
| `soxl_soxx_trend_income` | `ibkr-quant-live-demo01-service` | `live-u00000001` | `live` | true | true |
| `tqqq_growth_income` | `ibkr-quant-live-demo02-service` | `live-u00000002` | `live` | true | true |
| `global_etf_rotation` | `ibkr-quant-live-demo03-service` | `live-u00000003` | `live` | true | true |
| `russell_top50_leader_rotation` | `ibkr-quant-live-demo04-service` | `live-u00000004` | `live` | true | true |
| `us_combo_shadow` | `interactive-brokers-us-combo-shadow-service` | `us-combo-shadow` | `shadow` | false | false |

## Local validation

```bash
uv run --no-sync python scripts/validate_runtime_target_manifest.py
uv run --no-sync python scripts/validate_runtime_target_manifest.py --json
uv run --no-sync python -m pytest -q tests/test_runtime_target_manifest.py
```

The manual `Inspect Historical IBKR Execution` workflow resolves the actual live
service from protected inventory. Its optional execution-ledger summary also
aggregates UTC claim dates and signal/effective dates for claims without outcomes.
Unclassified or missing dates remain `null`. These are local execution records,
not a broker open-order count or authorization to clear a claim. The diagnostic
reads bounded objects without connecting to the broker and emits no account,
order, object URI, marker key or financial values.

## Short service names and staged migration

The four synthetic live examples use `ibkr-quant-live-demoNN-service`, with no
account identifier in the service name. Each is 30 characters; a 13-character
`cand-01234567` tag gives a combined length of 43, within the shared
`cloud-run-tags/v1` budget of 46. Production candidates use a private, unique
opaque slot instead of `demoNN`; resolve the exact old-to-new mapping from the
approved protected inventory. The examples are not that mapping. The shadow
example is outside this migration.

Set the same approved short name in every applicable protected inventory field:
`service`, `service_name` and `runtime_target.service_name`. The existing sync-plan
builder rejects a mismatch and runs the shared tag preflight. Do not add an
implicit long-to-short fallback: missing, duplicate, ambiguous or mismatched
bindings must stop preparation. Keep account selectors, strategy profiles,
execution modes and risk settings unchanged when preparing a candidate inventory.
The public manifest cannot change a deployed target or the protected inventory.

Cloud Run does not rename an existing service in place. A later approved operation
must create a replacement and explicitly migrate consumers. Before requesting
that operation, prepare and review the following against a fresh source readback:

1. Bind the exact old/new service pair, project, region and source revision; verify
   the destination is absent or belongs to this same approved migration. An
   unknown destination owner or service collision blocks the operation.
2. Revalidate the runtime-target fingerprint, execution claims, continuity and
   strategy-release bindings. A changed `service_name` changes target identity;
   carrying the old fingerprint, release admission or continuity receipt forward
   without revalidation is not valid. Do not reset, duplicate or fabricate order
   markers or opening state.
3. Inventory Scheduler URLs and OIDC audiences, health probes, reconciliation,
   account-facts consumers, notification producers, runtime-setting selectors and
   rollback references. Prepare coordinated updates so both services cannot
   execute the same account concurrently. Do not enable a Scheduler job or
   execution on the replacement as part of source preparation.
4. Obtain separate owner authorization bound to the destination and reviewed
   revision before any deployment, traffic, protected configuration, IAM, Secret
   or Scheduler mutation. Use the established guarded workflow and require its
   dry-run and before/after readbacks; this document adds no workflow or bypass.
5. Keep the existing service and its evidence until the approved migration has
   verified consumer adoption and rollback. An interrupted or uncertain migration
   requires reconciliation and a fresh readback before another attempt; never
   infer success from a short name or a green offline test.

The source-only short-name change leaves all five example targets disabled.
It does not deploy, change traffic, switch execution mode, approve continuity,
qualify PAPER sessions or enable live trading, Kelly or stop-loss controls.
