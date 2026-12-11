#!/usr/bin/env bash
set -euo pipefail

repo_dir="$(cd "$(dirname "$0")/.." && pwd)"
caller_file="$repo_dir/.github/workflows/sync-cloud-run-env.yml"
workflow_file="$repo_dir/.github/workflows/sync-cloud-run-env-protected.yml"

if grep -Fq 'workflow_run:' "$caller_file"; then
  echo "deploy workflow must require a manual dispatch" >&2
  exit 1
fi
grep -Fq "if: github.event_name == 'workflow_dispatch'" "$caller_file"

# Validate binding shapes without coupling the contract to one environment.
grep -Fq 'GCP_WORKLOAD_IDENTITY_PROVIDER: ${{ secrets.GCP_WORKLOAD_IDENTITY_PROVIDER }}' "$workflow_file"
grep -Fq 'GCP_WORKLOAD_IDENTITY_SERVICE_ACCOUNT: ${{ secrets.GCP_WORKLOAD_IDENTITY_SERVICE_ACCOUNT }}' "$workflow_file"
grep -Fq 'GCP_SCHEDULER_SERVICE_ACCOUNT: ${{ secrets.IBKR_SCHEDULER_SERVICE_ACCOUNT }}' "$workflow_file"
grep -Fq 'permissions:' "$workflow_file"
grep -Fq 'id-token: write' "$workflow_file"
grep -Fq 'workload_identity_provider: ${{ env.GCP_WORKLOAD_IDENTITY_PROVIDER }}' "$workflow_file"
grep -Fq 'service_account: ${{ env.GCP_WORKLOAD_IDENTITY_SERVICE_ACCOUNT }}' "$workflow_file"
grep -Fq 'uses: actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803' "$workflow_file"
grep -Fq 'uses: actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a1' "$workflow_file"
grep -Fq 'uv sync --frozen --no-dev' "$workflow_file"
grep -Fq 'IBKR_RECONCILIATION_RECOVERY_STATE_LEDGER_URI: ${{ vars.IBKR_RECONCILIATION_RECOVERY_STATE_LEDGER_URI }}' "$workflow_file"
grep -Fq 'Fetch opt-in immutable recovery state ledger' "$workflow_file"
grep -Fq 'AUTHORIZED_LEDGER_PREFIX: ${{ env.IBKR_RECONCILIATION_RECOVERY_STATE_LEDGER_PREFIX || secrets.IBKR_RECONCILIATION_RECOVERY_STATE_LEDGER_PREFIX }}' "$workflow_file"
grep -Fq 'ledger_suffix="${RECOVERY_STATE_LEDGER_URI#"$authorized_prefix"}"' "$workflow_file"
python3 - "$workflow_file" <<'PY'
from pathlib import Path
import subprocess, sys

lines = Path(sys.argv[1]).read_text().splitlines()
start = next(i for i, line in enumerate(lines) if "Fetch opt-in immutable recovery state ledger" in line)
run_start = next(i for i in range(start + 1, len(lines)) if lines[i].strip() == "run: |") + 1
guard_lines = []
for line in lines[run_start:]:
    if line.strip() and not line.startswith("          "):
        break
    stripped = line[10:] if line.startswith("          ") else line
    if "recovery_state_ledger_path=" in stripped:
        break
    guard_lines.append(stripped)
snippet = "\n".join(guard_lines)
assert "AUTHORIZED_LEDGER_PREFIX" in snippet
assert "ledger_suffix" in snippet
assert "^[A-Za-z0-9]" in snippet

def run_guard(prefix: str, uri: str) -> int:
    proc = subprocess.run(
        ["bash", "-c", snippet],
        env={
            "PATH": "/usr/bin:/bin",
            "AUTHORIZED_LEDGER_PREFIX": prefix,
            "RECOVERY_STATE_LEDGER_URI": uri,
            "INPUT_INITIAL_STATE_SOURCE_RUN_ID": "",
        },
        capture_output=True,
        text=True,
    )
    return proc.returncode

valid_prefix = "gs://synthetic-ledger/reconciliation-recovery/ibkr/state"
assert run_guard(valid_prefix, f"{valid_prefix}/ledger-1.json") == 0
assert run_guard("", f"{valid_prefix}/ledger-1.json") != 0
assert run_guard(valid_prefix, "gs://synthetic-other/reconciliation-recovery/ibkr/state/ledger-1.json") != 0
assert run_guard(valid_prefix, f"{valid_prefix}/nested/ledger-1.json") != 0
assert run_guard(valid_prefix, f"{valid_prefix}/..json") != 0
assert run_guard(valid_prefix, f"{valid_prefix}/.json") != 0
assert run_guard(valid_prefix, f"{valid_prefix}/") != 0
PY
grep -Fq 'gcloud storage cp --quiet "${RECOVERY_STATE_LEDGER_URI}" "${recovery_state_ledger_path}" >/dev/null' "$workflow_file"
grep -Fq 'echo "IBKR_RECONCILIATION_RECOVERY_STATE_LEDGER_PATH=${recovery_state_ledger_path}" >> "$GITHUB_ENV"' "$workflow_file"

grep -Fq 'ENABLE_MAIN_PUSH_CLOUD_RUN_AUTOMATION: ${{ vars.ENABLE_MAIN_PUSH_CLOUD_RUN_AUTOMATION }}' "$workflow_file"
grep -Fq 'target:' "$caller_file"
grep -Fq 'default: configured' "$caller_file"
grep -Fq 'INPUT_DEPLOY_IMAGE: ${{ inputs.deploy_image }}' "$workflow_file"
grep -Fq '[ "${INPUT_DEPLOY_IMAGE:-true}" = "true" ]; }; then' "$workflow_file"
grep -Fq '[ "${INPUT_SYNC_ENV:-true}" = "true" ]; }; then' "$workflow_file"
grep -Fq 'INPUT_APPROVE_TRAFFIC_SHIFT: ${{ inputs.approve_traffic_shift }}' "$workflow_file"
grep -Fq 'INPUT_APPROVE_SCHEDULER_SYNC: ${{ inputs.approve_scheduler_sync }}' "$workflow_file"
grep -Fq 'Apply HK verify-only dispatch defaults' "$workflow_file"
grep -Fq '"strategy_profile": "hk_global_etf_tactical_rotation"' "$workflow_file"
grep -Fq 'echo "IBKR_DRY_RUN_ONLY=true"' "$workflow_file"
grep -Fq 'echo "IBKR_MARKET=HK"' "$workflow_file"
grep -Fq 'echo "IBKR_MARKET_EXCHANGE=SEHK"' "$workflow_file"
grep -Fq 'echo "CLOUD_RUN_ENV_SYNC_WAIT_FOR_COMMIT=false" >> "$GITHUB_ENV"' "$workflow_file"
grep -Fq 'CLOUD_RUN_SERVICE: ${{ secrets.CLOUD_RUN_SERVICE }}' "$workflow_file"
grep -Fq 'CLOUD_RUN_SERVICES: ${{ secrets.CLOUD_RUN_SERVICES }}' "$workflow_file"
grep -Fq 'CLOUD_RUN_SERVICE_TARGETS_JSON: ${{ vars.CLOUD_RUN_SERVICE_TARGETS_JSON || secrets.CLOUD_RUN_SERVICE_TARGETS_JSON }}' "$caller_file"
grep -Fq 'CLOUD_RUN_ENV_SYNC_WAIT_FOR_COMMIT: ${{ vars.CLOUD_RUN_ENV_SYNC_WAIT_FOR_COMMIT }}' "$workflow_file"
grep -Fq 'CLOUD_SCHEDULER_LOCATION: ${{ vars.CLOUD_SCHEDULER_LOCATION }}' "$workflow_file"
grep -Fq 'CLOUD_SCHEDULER_MAIN_TIME: ${{ vars.CLOUD_SCHEDULER_MAIN_TIME }}' "$workflow_file"
grep -Fq 'CLOUD_SCHEDULER_PROBE_TIME: ${{ vars.CLOUD_SCHEDULER_PROBE_TIME }}' "$workflow_file"
grep -Fq 'CLOUD_SCHEDULER_PRECHECK_TIME: ${{ vars.CLOUD_SCHEDULER_PRECHECK_TIME }}' "$workflow_file"
grep -Fq 'RUNTIME_TARGET_JSON: ${{ vars.RUNTIME_TARGET_JSON || secrets.RUNTIME_TARGET_JSON }}' "$caller_file"
grep -Fq 'ACCOUNT_GROUP: ${{ vars.ACCOUNT_GROUP }}' "$workflow_file"
grep -Fq 'IB_ACCOUNT_GROUP_CONFIG_SECRET_NAME: ${{ vars.IB_ACCOUNT_GROUP_CONFIG_SECRET_NAME }}' "$workflow_file"
grep -Fq 'IBKR_STRATEGY_PLUGIN_MOUNTS_JSON: ${{ vars.IBKR_STRATEGY_PLUGIN_MOUNTS_JSON }}' "$workflow_file"
grep -Fq 'IBKR_FEATURE_SNAPSHOT_FALLBACK_MODE: ${{ vars.IBKR_FEATURE_SNAPSHOT_FALLBACK_MODE }}' "$workflow_file"
grep -Fq 'IBKR_FEATURE_SNAPSHOT_FALLBACK_CACHE_DIR: ${{ vars.IBKR_FEATURE_SNAPSHOT_FALLBACK_CACHE_DIR }}' "$workflow_file"
grep -Fq 'IBKR_FEATURE_SNAPSHOT_MAX_STALE_DAYS: ${{ vars.IBKR_FEATURE_SNAPSHOT_MAX_STALE_DAYS }}' "$workflow_file"
grep -Fq 'IBKR_FORCE_RUN: ${{ vars.IBKR_FORCE_RUN }}' "$workflow_file"
grep -Fq 'INCOME_LAYER_ENABLED: ${{ vars.INCOME_LAYER_ENABLED }}' "$workflow_file"
grep -Fq 'INCOME_LAYER_START_USD: ${{ vars.INCOME_LAYER_START_USD }}' "$workflow_file"
grep -Fq 'INCOME_LAYER_MAX_RATIO: ${{ vars.INCOME_LAYER_MAX_RATIO }}' "$workflow_file"
grep -Fq 'DCA_MODE: ${{ vars.DCA_MODE }}' "$workflow_file"
grep -Fq 'DCA_BASE_INVESTMENT_USD: ${{ vars.DCA_BASE_INVESTMENT_USD }}' "$workflow_file"
grep -Fq 'IBIT_ZSCORE_EXIT_ENABLED: ${{ vars.IBIT_ZSCORE_EXIT_ENABLED }}' "$workflow_file"
grep -Fq 'IBIT_ZSCORE_EXIT_MODE: ${{ vars.IBIT_ZSCORE_EXIT_MODE }}' "$workflow_file"
grep -Fq 'IBIT_ZSCORE_EXIT_PARKING_SYMBOL: ${{ vars.IBIT_ZSCORE_EXIT_PARKING_SYMBOL }}' "$workflow_file"
grep -Fq 'IBIT_ZSCORE_EXIT_RISK_REDUCED_EXPOSURE: ${{ vars.IBIT_ZSCORE_EXIT_RISK_REDUCED_EXPOSURE }}' "$workflow_file"
grep -Fq 'IBIT_ZSCORE_EXIT_RISK_OFF_EXPOSURE: ${{ vars.IBIT_ZSCORE_EXIT_RISK_OFF_EXPOSURE }}' "$workflow_file"
grep -Fq 'IBIT_ZSCORE_EXIT_ALLOW_OUTSIDE_EXECUTION_WINDOW: ${{ vars.IBIT_ZSCORE_EXIT_ALLOW_OUTSIDE_EXECUTION_WINDOW }}' "$workflow_file"
grep -Fq 'IBKR_MARKET_SIGNAL_HANDOFF_INDEX_URI: ${{ vars.IBKR_MARKET_SIGNAL_HANDOFF_INDEX_URI }}' "$workflow_file"
grep -Fq 'IBKR_MARKET_SIGNAL_HANDOFF_MANIFEST_URI: ${{ vars.IBKR_MARKET_SIGNAL_HANDOFF_MANIFEST_URI }}' "$workflow_file"
grep -Fq 'IBKR_MARKET_SIGNAL_CONSUMPTION_AUDIT_URI: ${{ vars.IBKR_MARKET_SIGNAL_CONSUMPTION_AUDIT_URI }}' "$workflow_file"
grep -Fq 'IBKR_MARKET_SIGNAL_CACHE_DIR: ${{ vars.IBKR_MARKET_SIGNAL_CACHE_DIR }}' "$workflow_file"
grep -Fq 'IBKR_MARKET_SIGNAL_REQUIRED: ${{ vars.IBKR_MARKET_SIGNAL_REQUIRED }}' "$workflow_file"
grep -Fq 'IBKR_MARKET_SIGNAL_FALLBACK_MODE: ${{ vars.IBKR_MARKET_SIGNAL_FALLBACK_MODE }}' "$workflow_file"
grep -Fq 'IBKR_MARKET_SIGNAL_MAX_STALE_DAYS: ${{ vars.IBKR_MARKET_SIGNAL_MAX_STALE_DAYS }}' "$workflow_file"
grep -Fq 'STRATEGY_PLUGIN_ALERT_CHANNELS: ${{ vars.STRATEGY_PLUGIN_ALERT_CHANNELS }}' "$workflow_file"
grep -Fq 'STRATEGY_PLUGIN_ALERT_EMAIL_RECIPIENTS: ${{ vars.STRATEGY_PLUGIN_ALERT_EMAIL_RECIPIENTS }}' "$workflow_file"
grep -Fq 'STRATEGY_PLUGIN_ALERT_EMAIL_SENDER_PASSWORD_SECRET_NAME: ${{ vars.STRATEGY_PLUGIN_ALERT_EMAIL_SENDER_PASSWORD_SECRET_NAME }}' "$workflow_file"
grep -Fq 'STRATEGY_PLUGIN_ALERT_TELEGRAM_CHAT_IDS: ${{ secrets.STRATEGY_PLUGIN_ALERT_TELEGRAM_CHAT_IDS }}' "$workflow_file"
grep -Fq 'STRATEGY_PLUGIN_ALERT_TELEGRAM_CHAT_IDS: ${{ secrets.STRATEGY_PLUGIN_ALERT_TELEGRAM_CHAT_IDS }}' "$caller_file"
grep -Fq 'STRATEGY_PLUGIN_ALERT_TELEGRAM_CHAT_IDS: ${{ secrets.STRATEGY_PLUGIN_ALERT_TELEGRAM_CHAT_IDS }}' "$repo_dir/.github/workflows/env-sync-drift-check.yml"
grep -Fq 'STRATEGY_PLUGIN_ALERT_TELEGRAM_CHAT_IDS: ${{ secrets.STRATEGY_PLUGIN_ALERT_TELEGRAM_CHAT_IDS }}' "$repo_dir/.github/workflows/env-sync-drift-check-protected.yml"
grep -Fq 'STRATEGY_PLUGIN_ALERT_TELEGRAM_BOT_TOKEN_SECRET_NAME: ${{ vars.STRATEGY_PLUGIN_ALERT_TELEGRAM_BOT_TOKEN_SECRET_NAME }}' "$workflow_file"
grep -Fq 'TELEGRAM_TOKEN: ${{ secrets.TELEGRAM_TOKEN }}' "$workflow_file"
grep -Fq 'STRATEGY_PLUGIN_ALERT_EMAIL_SENDER_PASSWORD: ${{ secrets.STRATEGY_PLUGIN_ALERT_EMAIL_SENDER_PASSWORD }}' "$workflow_file"
grep -Fq 'STRATEGY_PLUGIN_ALERT_TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}' "$workflow_file"

grep -Fq 'Skipping Cloud Run automation because ENABLE_GITHUB_CLOUD_RUN_DEPLOY and ENABLE_GITHUB_ENV_SYNC are not true.' "$workflow_file"
grep -Fq 'Skipping Cloud Run automation on push because ENABLE_MAIN_PUSH_CLOUD_RUN_AUTOMATION is not true.' "$workflow_file"
grep -Fq 'uv run --no-sync python scripts/build_cloud_run_env_sync_plan.py --json' "$workflow_file"
grep -Fq 'scripts/build_cloud_run_env_sync_plan.py --json' "$workflow_file"
! grep -Fq 'sync_plan_json<<__SYNC_PLAN_JSON__' "$workflow_file"
! grep -Fq 'SYNC_PLAN_JSON: ${{ steps.strategy_requirements.outputs.sync_plan_json }}' "$workflow_file"
grep -Fq 'Cloud Run env sync did not resolve any targets' "$workflow_file"
grep -Fq 'TELEGRAM_TOKEN_SECRET_NAME or TELEGRAM_TOKEN' "$workflow_file"

grep -Fq 'Wait for Cloud Run deployment of current commit' "$workflow_file"
grep -Fq 'target_sha="${SOURCE_COMMIT}"' "$workflow_file"
grep -Fq 'Skipping Cloud Run commit wait because CLOUD_RUN_ENV_SYNC_WAIT_FOR_COMMIT is disabled.' "$workflow_file"
grep -Fq 'for target in plan["targets"]:' "$workflow_file"
grep -Fq "gcloud run services describe \"\${cloud_run_service}\" --region \"\${CLOUD_RUN_REGION}\" --format='value(spec.template.metadata.labels.commit-sha)'" "$workflow_file"
grep -Fq 'Timed out waiting for Cloud Run service ${cloud_run_service} to deploy commit ${target_sha}. Last seen commit: ${deployed_sha:-<none>}' "$workflow_file"
grep -Fq -- '--network=default' "$workflow_file"
grep -Fq -- '--subnet=default' "$workflow_file"
grep -Fq -- '--vpc-egress=private-ranges-only' "$workflow_file"
grep -Fq 'python3 scripts/reconcile_cloud_runtime.py' "$workflow_file"
grep -Fq -- '--platform=ibkr' "$workflow_file"
grep -Fq -- '--ensure-latest-traffic' "$workflow_file"
grep -Fq "steps.config.outputs.traffic_shift_enabled == 'true'" "$workflow_file"
grep -Fq "steps.config.outputs.scheduler_sync_enabled == 'true'" "$workflow_file"
grep -Fq -- '--no-traffic' "$workflow_file"
grep -Fq -- '--delete-legacy-schedulers' "$workflow_file"
grep -Fq '            --delete-legacy-schedulers' "$workflow_file"
grep -Fq 'HK verify scheduler migration requires the configured migration first.' "$workflow_file"
test "$(grep -Fc 'Skipping precheck scheduler migration for the isolated HK verify target.' "$workflow_file")" -eq 0
test "$(grep -Fc -- '--preserve-shared-monitor-dispatcher' "$workflow_file")" -eq 0
grep -Fq -- '--remove-env-vars=IBKR_MONITOR_DISPATCH_TARGETS_JSON' "$workflow_file"

grep -Fq 'emit_target_env_pairs()' "$workflow_file"
grep -Fq 'emit_target_remove_env_vars()' "$workflow_file"
grep -Fq 'emit_target_label_pairs()' "$workflow_file"
grep -Fq 'shared_env_pairs=()' "$workflow_file"
grep -Fq 'shared_secret_pairs=()' "$workflow_file"
grep -Fq 'shared_remove_env_vars=(' "$workflow_file"
grep -Fq 'shared_remove_secret_vars=(' "$workflow_file"
grep -Fq 'shared_secret_pairs+=("TELEGRAM_TOKEN=${TELEGRAM_TOKEN_SECRET_NAME}:latest")' "$workflow_file"
grep -Fq 'shared_secret_pairs+=("STRATEGY_PLUGIN_ALERT_EMAIL_SENDER_PASSWORD=${STRATEGY_PLUGIN_ALERT_EMAIL_SENDER_PASSWORD_SECRET_NAME}:latest")' "$workflow_file"
grep -Fq 'shared_secret_pairs+=("STRATEGY_PLUGIN_ALERT_TELEGRAM_BOT_TOKEN=${STRATEGY_PLUGIN_ALERT_TELEGRAM_BOT_TOKEN_SECRET_NAME}:latest")' "$workflow_file"
grep -Fq 'shared_env_pairs+=("STRATEGY_PLUGIN_ALERT_CHANNELS=${STRATEGY_PLUGIN_ALERT_CHANNELS}")' "$workflow_file"
grep -Fq 'shared_remove_env_vars+=("STRATEGY_PLUGIN_ALERT_CHANNELS")' "$workflow_file"
grep -Fq 'shared_env_pairs+=("STRATEGY_PLUGIN_ALERT_TELEGRAM_CHAT_IDS=${STRATEGY_PLUGIN_ALERT_TELEGRAM_CHAT_IDS}")' "$workflow_file"
grep -Fq 'shared_remove_env_vars+=("STRATEGY_PLUGIN_ALERT_TELEGRAM_BOT_TOKEN")' "$workflow_file"
grep -Fq 'mapfile -t target_env_pairs < <(emit_target_env_pairs "${target_index}")' "$workflow_file"
grep -Fq 'mapfile -t target_remove_env_vars < <(emit_target_remove_env_vars "${target_index}")' "$workflow_file"
grep -Fq 'mapfile -t target_label_pairs < <(emit_target_label_pairs "${target_index}")' "$workflow_file"
grep -Fq 'env_pairs=("${target_env_pairs[@]}" "${shared_env_pairs[@]}")' "$workflow_file"
grep -Fq 'remove_env_vars=("${target_remove_env_vars[@]}" "${shared_remove_env_vars[@]}")' "$workflow_file"
grep -Fq 'secret_pairs=("${shared_secret_pairs[@]}")' "$workflow_file"
grep -Fq 'remove_secret_vars=("${shared_remove_secret_vars[@]}")' "$workflow_file"
grep -Fq 'run services update "${cloud_run_service}"' "$workflow_file"
grep -Fq -- '--remove-secrets "$(IFS=,; echo "${remove_secret_vars[*]}")' "$workflow_file"
grep -Fq -- '--update-secrets "$(IFS=,; echo "${secret_pairs[*]}")' "$workflow_file"
grep -Fq -- '--concurrency 1' "$workflow_file"
grep -Fq -- '--max-instances 1' "$workflow_file"
grep -Fq -- '--no-allow-unauthenticated' "$workflow_file"
grep -Fq -- '--remove-env-vars "$(IFS=,; echo "${remove_env_vars[*]}")' "$workflow_file"
grep -Fq -- '--update-env-vars "^|^$(join_by_delimiter "|" "${env_pairs[@]}")' "$workflow_file"
grep -Fq -- '--update-labels "$(IFS=,; echo "${target_label_pairs[*]}")' "$workflow_file"
test "$(grep -Fc '"IBKR_MONITOR_DISPATCH_TARGETS_JSON"' "$workflow_file")" -eq 0
test "$(grep -Fc 'monitor_dispatch_targets_file=' "$workflow_file")" -eq 0
test "$(grep -Fc 'shared_env_pairs+=("IBKR_MONITOR_DISPATCH_TARGETS_JSON=' "$workflow_file")" -eq 0
test "$(grep -Fc '"probe_time": scheduler.get("probe_time")' "$workflow_file")" -eq 0
grep -Fq 'Sync Cloud Scheduler schedule' "$workflow_file"
grep -Fq 'scheduler_location="${CLOUD_SCHEDULER_LOCATION:-${CLOUD_RUN_REGION}}"' "$workflow_file"
grep -Fq 'Cloud Scheduler schedule sync requires GCP_SCHEDULER_SERVICE_ACCOUNT.' "$workflow_file"
grep -Fq 'gcloud run services add-iam-policy-binding "${cloud_run_service}"' "$workflow_file"
grep -Fq -- '--member="serviceAccount:${GCP_SCHEDULER_SERVICE_ACCOUNT}"' "$workflow_file"
grep -Fq -- '--member="serviceAccount:${GCP_RUNTIME_SERVICE_ACCOUNT}"' "$workflow_file"
grep -Fq -- '--role="roles/run.invoker"' "$workflow_file"
grep -Fq 'scheduler = target.get("scheduler") or {}' "$workflow_file"
grep -Fq 'timezone = str(scheduler.get("timezone") or env.get("IBKR_MARKET_TIMEZONE") or "").strip()' "$workflow_file"
grep -Fq 'timezone = "Asia/Hong_Kong" if market == "HK" else "America/New_York"' "$workflow_file"
grep -Fq 'configured_time("CLOUD_SCHEDULER_MAIN_TIME", "45 15 * * 1-5")' "$workflow_file"
grep -Fq 'configured_time("CLOUD_SCHEDULER_PROBE_TIME", "35 9,15 * * 1-5")' "$workflow_file"
grep -Fq 'str(scheduler.get("precheck_time") or configured_time("CLOUD_SCHEDULER_PRECHECK_TIME", "45 9 * * 1-5"))' "$workflow_file"
grep -Fq 'str(bool(target.get("standard_execution_enabled", False))).lower()' "$workflow_file"
grep -Fq 'IFS=$'\''\t'\'' read -r cloud_run_service market_timezone main_time warmup_time precheck_time standard_execution_enabled drill_precheck_enabled main_attempt_deadline <<< "${update}"' "$workflow_file"
grep -Fq 'scheduler_job_candidates+=("${cloud_run_service%-service}-scheduler")' "$workflow_file"
grep -Fq 'scheduler_job_candidates+=("${cloud_run_service}-scheduler")' "$workflow_file"
grep -Fq 'for candidate_job in "${scheduler_job_candidates[@]}"; do' "$workflow_file"
grep -Fq 'current_schedule="$(gcloud scheduler jobs describe "${candidate_job}"' "$workflow_file"
grep -Fq 'job_name="${candidate_job}"' "$workflow_file"
grep -Fq 'job_exists="true"' "$workflow_file"
grep -Fq 'current_schedule="0 0 * * *"' "$workflow_file"
grep -Fq 'desired_schedule="$(CURRENT_SCHEDULE="${current_schedule}" SCHEDULE_TIME="${main_time}" python - <<' "$workflow_file"
grep -Fq 'if len(time_fields) == 5:' "$workflow_file"
grep -Fq 'print(" ".join(time_fields))' "$workflow_file"
grep -Fq 'print(" ".join([*time_fields, *current_fields[2:]]))' "$workflow_file"
grep -Fq 'gcloud scheduler jobs update http "${job_name}"' "$workflow_file"
grep -Fq 'gcloud scheduler jobs create http "${job_name}"' "$workflow_file"
grep -Fq -- '--schedule="${desired_schedule}"' "$workflow_file"
grep -Fq -- '--time-zone="${market_timezone}"' "$workflow_file"
grep -Fq 'main_attempt_deadline_args+=(--attempt-deadline="${main_attempt_deadline}")' "$workflow_file"
test "$(grep -Fc '"${main_attempt_deadline_args[@]}"' "$workflow_file")" -eq 2
grep -Fq -- '--oidc-service-account-email="${GCP_SCHEDULER_SERVICE_ACCOUNT}"' "$workflow_file"
grep -Fq -- '--oidc-token-audience="${service_url}"' "$workflow_file"
grep -Fq 'desired_precheck_schedule="$(CURRENT_SCHEDULE="${desired_schedule}" SCHEDULE_TIME="${precheck_time}" python - <<' "$workflow_file"
grep -Fq 'precheck_job_name="${cloud_run_service%-service}-precheck-scheduler"' "$workflow_file"
grep -Fq 'precheck_uri="${service_url}/dry-run"' "$workflow_file"
grep -Fq 'gcloud scheduler jobs update http "${precheck_job_name}"' "$workflow_file"
grep -Fq 'gcloud scheduler jobs create http "${precheck_job_name}"' "$workflow_file"
# Precheck may collide with other dry-runs on maxScale=1; retry transient 429s.
# Keep /run without these retries to avoid duplicate live submits.
test "$(grep -Fc -- '--attempt-deadline=180s' "$workflow_file")" -eq 2
test "$(grep -Fc -- '--max-retry-attempts="${precheck_retry_attempts}"' "$workflow_file")" -eq 2
test "$(grep -Fc -- '--min-backoff=120s' "$workflow_file")" -eq 2
test "$(grep -Fc -- '--max-backoff=300s' "$workflow_file")" -eq 2
test "$(grep -Fc -- '--max-retry-duration="${precheck_retry_duration}"' "$workflow_file")" -eq 2
test "$(grep -Fc -- '--max-retry-attempts=0' "$workflow_file")" -eq 0
grep -Fq 'managed_scheduler_jobs=("${job_name}" "${warmup_job_name}" "${precheck_job_name}")' "$workflow_file"
grep -Fq 'for managed_job_name in "${managed_scheduler_jobs[@]}"; do' "$workflow_file"
grep -Fq 'gcloud scheduler jobs resume "${managed_job_name}"' "$workflow_file"
grep -Fq 'gcloud scheduler jobs pause "${managed_job_name}"' "$workflow_file"
grep -Fq 'managed_job_state_after=' "$workflow_file"
grep -Fq 'Scheduler state readback failed' "$workflow_file"
test "$(grep -Fc 'monitor_job_name="interactive-brokers-monitor-dispatcher-scheduler"' "$workflow_file")" -eq 0

grep -Fq '"CRISIS_ALERT_GOOGLE_VOICE_TO"' "$workflow_file"
grep -Fq '"CRISIS_ALERT_GOOGLE_VOICE_SENDER_PASSWORD"' "$workflow_file"
grep -Fq '"CRISIS_ALERT_SMTP_PASSWORD"' "$workflow_file"
grep -Fq '"IB_CLIENT_ID"' "$workflow_file"
grep -Fq '"IB_GATEWAY_INSTANCE_NAME"' "$workflow_file"
grep -Fq '"IB_GATEWAY_MODE"' "$workflow_file"

# The source-bound candidate is protected before the first Cloud Run deploy.
grep -Fq 'IBKR_ARTIFACT_REGISTRY_ROLLBACK_DIGESTS: ${{ vars.IBKR_ARTIFACT_REGISTRY_ROLLBACK_DIGESTS }}' "$workflow_file"
grep -Fq 'python3 scripts/refresh_artifact_registry_keep.py' "$workflow_file"
grep -Fq -- '--candidate "${immutable_image}"' "$workflow_file"
python3 - "$workflow_file" <<'PY'
from pathlib import Path
import sys

source = Path(sys.argv[1]).read_text()
assert source.index('python3 scripts/refresh_artifact_registry_keep.py') < source.index('gcloud run deploy "${cloud_run_service}"')
assert 'gcloud artifacts docker images delete' not in source
assert 'gcloud run revisions delete' not in source
assert 'set-cleanup-policies' not in source  # policy updates stay in the tested helper
PY
