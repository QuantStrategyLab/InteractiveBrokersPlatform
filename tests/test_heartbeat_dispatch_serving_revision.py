from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/execution-report-heartbeat.yml"


def _publisher_job() -> str:
    text = WORKFLOW.read_text(encoding="utf-8")
    start = text.index("  account-facts-publisher:")
    return text[start:]


def test_dispatch_without_report_name_resolves_the_serving_revision_like_the_schedule():
    # A manual run must not depend on the pinned IBKR_ACCOUNT_FACTS_RUNTIME_REVISION secret,
    # which goes stale at every redeploy; only an explicit report name keeps the pinned path
    # (the publisher forbids serving-revision resolution together with a named report).
    job = _publisher_job()
    assert (
        "IBKR_ACCOUNT_FACTS_RESOLVE_SERVING_REVISION: ${{ (github.event_name == 'schedule' || "
        "inputs.account_facts_report_name == '') && 'true' || 'false' }}"
    ) in job
    assert 'IBKR_ACCOUNT_FACTS_STABLE_BINDING: "true"' in job
