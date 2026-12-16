from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"


def test_heartbeat_does_not_publish_digest_candidates():
    # Candidate publication belongs to the Cloud Run digest jobs and digest-candidates-daily.yml.
    # The heartbeat step duplicated it without the per-account DIGEST_* identity and failed the run.
    protected = (WORKFLOWS / "execution-report-heartbeat-protected.yml").read_text(encoding="utf-8")
    assert "emit_unified_digest_candidates" not in protected
    assert "unified digest candidates" not in protected
    daily = (WORKFLOWS / "digest-candidates-daily.yml").read_text(encoding="utf-8")
    assert "uses: ./.github/workflows/digest-candidates-emit.yml" in daily
