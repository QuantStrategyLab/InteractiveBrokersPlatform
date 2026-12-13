import re
import tomllib
from pathlib import Path


def _job_block(workflow: str, name: str) -> str:
    header = f"  {name}:"
    start = workflow.index(header)
    tail = workflow[start:]
    next_job = re.search(r"(?m)^  [A-Za-z0-9_-]+:\s*$", tail[len(header):])
    if next_job is None:
        return tail
    return tail[:len(header) + next_job.start()]


def test_pyproject_declares_runtime_and_test_dependencies() -> None:
    pyproject = Path("pyproject.toml").read_text(encoding="utf-8")

    assert "dependencies = [" in pyproject
    assert "quant-platform-kit @ git+https://github.com/QuantStrategyLab/" in pyproject
    assert "us-equity-strategies @ git+https://github.com/QuantStrategyLab/" in pyproject
    assert "hk-equity-strategies @ git+https://github.com/QuantStrategyLab/" in pyproject
    assert "[project.optional-dependencies]" in pyproject
    assert "test = [" in pyproject


def test_ci_docker_and_runtime_monitoring_use_uv_lock() -> None:
    ci = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    dockerfile = Path("Dockerfile").read_text(encoding="utf-8")
    env_sync = Path(".github/workflows/sync-cloud-run-env-protected.yml").read_text(encoding="utf-8")
    runtime_guard = Path(".github/workflows/runtime-guard-protected.yml").read_text(encoding="utf-8")
    runtime_target_lifecycle = Path(".github/workflows/runtime-target-lifecycle.yml").read_text(
        encoding="utf-8"
    )
    execution_report_heartbeat = Path(".github/workflows/execution-report-heartbeat.yml").read_text(
        encoding="utf-8"
    )
    protected_heartbeat = Path(".github/workflows/execution-report-heartbeat-protected.yml").read_text(
        encoding="utf-8"
    )
    heartbeat_job = _job_block(protected_heartbeat, "heartbeat")
    publisher_job = _job_block(execution_report_heartbeat, "account-facts-publisher")
    lockfile = Path("uv.lock").read_text(encoding="utf-8")

    assert lockfile.startswith("version = ")
    assert "uv sync --frozen --extra test" in ci
    assert "uv run --no-sync ruff check --exclude external ." in ci
    assert "uv run --no-sync python scripts/check_qpk_pin_consistency.py" in ci
    assert "uv sync --frozen --no-dev" in env_sync
    assert "uv run --no-sync python scripts/build_cloud_run_env_sync_plan.py --json" in env_sync
    setup_uv = "uses: astral-sh/setup-uv@37802adc94f370d6bfd71619e3f0bf239e1f3b78"
    for workflow in (runtime_guard, runtime_target_lifecycle, heartbeat_job):
        assert setup_uv in workflow
        assert workflow.count(setup_uv) == 1
        assert workflow.index(setup_uv) < workflow.index("google-github-actions/auth@7c6bc770dae815cd3e89ee6cdf493a5fab2cc093")
        assert "actions/setup-python" not in workflow
        assert "python -m pip install" not in workflow
        assert workflow.count("uv sync --frozen --no-dev") == 1
    assert "uv run --no-sync python scripts/cloud_run_runtime_guard.py" in runtime_guard
    assert "uv run --no-sync python scripts/cloud_run_runtime_guard.py" in runtime_target_lifecycle
    assert "uv run --no-sync python scripts/execution_report_heartbeat.py" in runtime_target_lifecycle
    assert "uv run --no-sync python scripts/execution_report_heartbeat.py" in heartbeat_job
    assert "uv run --no-sync python -m scripts.publish_account_facts_from_report" in publisher_job
    assert publisher_job.count(setup_uv) == 1
    assert publisher_job.count("uv sync --frozen --no-dev") == 1
    assert publisher_job.count("google-github-actions/auth@7c6bc770dae815cd3e89ee6cdf493a5fab2cc093") == 1
    assert publisher_job.index(setup_uv) < publisher_job.index("google-github-actions/auth@7c6bc770dae815cd3e89ee6cdf493a5fab2cc093")
    assert "needs:" not in publisher_job
    assert "run: python scripts/cloud_run_runtime_guard.py" not in runtime_guard
    assert "          python scripts/cloud_run_runtime_guard.py" not in runtime_target_lifecycle
    assert 'name = "pandas-market-calendars"' in lockfile
    assert 'pandas-market-calendars==5.4.0' not in runtime_target_lifecycle
    assert 'pandas-market-calendars==5.4.0' not in execution_report_heartbeat
    assert 'pandas-market-calendars==5.4.0' not in heartbeat_job
    assert "Traceback|ImportError|ModuleNotFoundError" in runtime_target_lifecycle
    assert "IBKR_RECONCILIATION_RECOVERY_STATE_LEDGER_URI" in env_sync
    assert "Fetch opt-in immutable recovery state ledger" in env_sync
    assert "gcloud storage cp --quiet" in env_sync
    assert "COPY . ." in dockerfile
    assert dockerfile.index("COPY . .") < dockerfile.index("uv sync --frozen --no-dev")
    assert "uv sync --frozen --no-dev" in dockerfile
    assert "python -m pip install -r requirements.txt" not in dockerfile
    assert "--no-install-project" not in ci
    assert "--no-install-project" not in env_sync
    assert "--no-install-project" not in dockerfile


def test_ci_uses_declared_immutable_internal_dependency_revisions() -> None:
    pyproject = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    lockfile = Path("uv.lock").read_text(encoding="utf-8")
    ci = _job_block(Path(".github/workflows/ci.yml").read_text(encoding="utf-8"), "test")
    revisions = {}
    for dependency in pyproject["project"]["dependencies"]:
        match = re.search(r"QuantStrategyLab/([^/]+)\.git@([0-9a-f]{40})$", dependency)
        if match:
            revisions[match.group(1)] = match.group(2)

    assert set(revisions) == {
        "HkEquityStrategies",
        "QuantPlatformKit",
        "UsEquityStrategies",
    }
    qsl = tomllib.loads(Path("qsl.toml").read_text(encoding="utf-8"))
    assert qsl["qsl"]["requires"]["quant_platform_kit"] == revisions["QuantPlatformKit"]
    for repository, revision in revisions.items():
        assert f"{repository}.git?rev={revision}#{revision}" in lockfile
    assert "uv run --no-sync python scripts/check_qpk_pin_consistency.py --from-qsl" in ci
    assert "QPK_EXPECTED_PIN=" not in ci
    assert "ref: main" not in ci
    assert "Resolve QuantPlatformKit ref" not in ci
    assert "repository: QuantStrategyLab/" not in ci
    assert "external/" not in ci
    assert "uv pip install --no-deps -e external/" not in ci


def test_tqqq_research_overlay_is_immutable_isolated_and_has_no_cloud_identity() -> None:
    offline = _job_block(Path(".github/workflows/ci.yml").read_text(), "tqqq-offline-risk")
    source = Path("src/interactive_brokers_platform/application/tqqq_offline_risk.py").read_text()
    for env_key, code_key in (("UES_OFFLINE_SHA", "UES_REVISION"), ("QPK_OFFLINE_SHA", "QPK_REVISION")):
        sha = re.search(rf"{env_key}: ([0-9a-f]{{40}})$", offline, re.M).group(1)
        assert f'{code_key} = "{sha}"' in source
    assert "ref: ${{ env.UES_OFFLINE_SHA }}" in offline
    assert "IBKR_REQUIRE_TQQQ_OFFLINE" in offline
    assert 'c.find("skipped")' in offline
    assert "uv --no-config pip install" in offline
    assert "google-github-actions/auth" not in offline
    assert "secrets." not in offline
    assert "gcloud " not in offline
