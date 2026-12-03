import base64
import copy
import json

import pytest

from scripts import prepare_additional_account_facts_recovery as recovery
from scripts import diagnose_account_facts_identity as diagnostic
from tests.test_diagnose_account_facts_identity import _environment, _report, _metadata, NOW, PRIVATE


@pytest.fixture
def case(monkeypatch):
    _, targets = _environment(monkeypatch, target="additional-2")
    expected = diagnostic.resolve_expected()
    report = _report(expected)
    revision = PRIVATE + "-serving-revision"
    report["diagnostics"]["runtime_revision"] = revision
    report["runtime_release_receipt"]["runtime_revision"] = revision
    metadata = _metadata(expected)
    metadata["status"]["traffic"] = [{"revisionName": revision, "percent": 100}]
    return dict(report=report, metadata=metadata, expected=expected,
                raw_targets=json.dumps(targets), slot="additional-2",
                expected_revision_hash=recovery.sha(revision),
                uri=expected["expected_report_prefix"] + "/2026-10/20261013T115958Z.json", now=NOW)


def test_updates_only_selected_revision_and_retains_exact_restore(case):
    original, updated, rotation = recovery.prepare(**case)
    assert original == json.loads(case["raw_targets"])
    assert updated["additional-1"] == original["additional-1"]
    assert updated["additional-3"] == original["additional-3"]
    changed = {k for k in original["additional-2"] if original["additional-2"][k] != updated["additional-2"][k]}
    assert changed == {"runtime_revision"}
    assert rotation["target_id"] == case["expected"]["target_id"]
    assert rotation["previous_source_binding_id"] != rotation["next_source_binding_id"]


def test_failed_report_returns_fixed_diagnostic_fields_without_private_data(case):
    case["report"]["summary"]["account_facts"]["account_ids"] = ["U00000999"]
    with pytest.raises(recovery.RecoveryError) as raised:
        recovery.prepare(**case)
    details = raised.value.details
    assert details["projection_reason"] == "account_identity_mismatch"
    assert details["account_facts_stages"]["account_identity"] != "verified"
    assert PRIVATE not in json.dumps(details) and "U00000999" not in json.dumps(details)


def test_legacy_report_without_optional_receipt_uses_existing_provenance_guards(case):
    case["report"].pop("runtime_release_receipt")
    original, updated, rotation = recovery.prepare(**case)
    assert updated["additional-2"]["runtime_revision"] != original["additional-2"]["runtime_revision"]
    assert rotation["next_source_binding_id"] != rotation["previous_source_binding_id"]


@pytest.mark.parametrize("change", ["slot", "hash", "split", "metadata_service", "report_revision",
                                    "receipt", "account", "scope", "stale", "configured", "duplicate"])
def test_rejects_changed_identity_stale_or_nonserving_evidence(case, change):
    c = copy.deepcopy(case)
    if change == "slot": c["slot"] = "primary-live"
    elif change == "hash": c["expected_revision_hash"] = "f" * 64
    elif change == "split": c["metadata"]["status"]["traffic"] = [{"revisionName": "other", "percent": 50}]
    elif change == "metadata_service": c["metadata"]["metadata"]["name"] = "other"
    elif change == "report_revision": c["report"]["diagnostics"]["runtime_revision"] = "other"
    elif change == "receipt": c["report"]["runtime_release_receipt"]["runtime_revision"] = "other"
    elif change == "account": c["report"]["summary"]["account_facts"]["account_ids"] = ["U00000999"]
    elif change == "scope": c["report"]["account_scope"] = "other"
    elif change == "stale": c["report"]["summary"]["account_facts"]["observed_at"] = "2020-01-01T00:00:00Z"
    elif change == "configured": c["expected"]["expected_runtime_revision"] = "other"
    elif change == "duplicate":
        targets = json.loads(c["raw_targets"])
        targets["additional-1"]["account_selector"] = targets["additional-2"]["account_selector"]
        c["raw_targets"] = json.dumps(targets)
    with pytest.raises(ValueError):
        recovery.prepare(**c)


def test_sealed_artifact_contains_restore_but_no_plaintext(monkeypatch, case):
    values = recovery.prepare(**case)
    encrypted_inputs = []
    def seal(key, value):
        encrypted_inputs.append((key, json.loads(value)))
        return b"opaque-test-ciphertext"
    monkeypatch.setattr(recovery, "_seal_secret", seal)
    key = {"key": base64.b64encode(bytes(range(32))).decode(), "key_id": "test-key"}
    result = recovery.seal_values(*values, {"publisher": key, "receiver": key})
    assert len(result) == 3
    assert [r["purpose"] for r in result] == ["restore", "adopt", "rotate"]
    assert PRIVATE not in json.dumps(result)
    assert [row[1] for row in encrypted_inputs] == list(values)


@pytest.mark.parametrize("keys", [{}, {"publisher": {}}, {"publisher": {}, "receiver": {}},
    {"publisher": {"key": "bad", "key_id": "test"}, "receiver": {"key": "bad", "key_id": "test"}}])
def test_rejects_invalid_protected_recipients_before_sealing(monkeypatch, case, keys):
    monkeypatch.setattr(recovery, "_seal_secret", lambda *_: pytest.fail("invalid key must not seal"))
    with pytest.raises((ValueError, KeyError)):
        recovery.seal_values(*recovery.prepare(**case), keys)


def test_primary_live_seals_revision_and_rotation_without_plaintext(monkeypatch):
    _environment(monkeypatch, target="primary-live")
    expected = diagnostic.resolve_expected()
    report = _report(expected)
    revision = PRIVATE + "-primary-serving-revision"
    report["diagnostics"]["runtime_revision"] = revision
    report["runtime_release_receipt"]["runtime_revision"] = revision
    metadata = _metadata(expected)
    metadata["status"]["traffic"] = [{"revisionName": revision, "percent": 100}]
    orig, updated, rotation = recovery.prepare_primary(
        report, metadata, expected=expected,
        expected_revision_hash=recovery.sha(revision),
        uri=expected["expected_report_prefix"] + "/2026-10/20261013T115958Z.json", now=NOW)
    assert orig == expected["expected_runtime_revision"]
    assert updated == revision
    assert rotation["target_id"] == expected["target_id"]
    assert rotation["previous_source_binding_id"] != rotation["next_source_binding_id"]

    encrypted_inputs = []
    def seal(key, value):
        encrypted_inputs.append((key, value))
        return b"opaque-primary-ciphertext"
    monkeypatch.setattr(recovery, "_seal_secret", seal)
    key = {"key": base64.b64encode(bytes(range(32))).decode(), "key_id": "test-key"}
    result = recovery.seal_primary_values(orig, updated, rotation, {"publisher": key, "receiver": key})
    assert [(r["purpose"], r["name"]) for r in result] == [
        ("restore", "IBKR_ACCOUNT_FACTS_RUNTIME_REVISION"),
        ("adopt", "IBKR_ACCOUNT_FACTS_RUNTIME_REVISION"),
        ("rotate", "IBKR_ACCOUNT_FACTS_SOURCE_ROTATION_JSON"),
    ]
    assert PRIVATE not in json.dumps(result)
    assert encrypted_inputs[0][1] == orig.encode("utf-8")
    assert encrypted_inputs[1][1] == updated.encode("utf-8")
    assert json.loads(encrypted_inputs[2][1]) == rotation


@pytest.mark.parametrize("bad_case", [
    "hash", "split", "empty_traffic", "null_percent", "metadata_service",
    "same_rev", "report_revision_mismatch", "no_receipt", "stale", "bad_keys",
])
def test_primary_live_rejects_invalid_or_fail_open_states(monkeypatch, bad_case):
    _environment(monkeypatch, target="primary-live")
    expected = diagnostic.resolve_expected()
    report = _report(expected)
    revision = PRIVATE + "-primary-serving-revision"
    report["diagnostics"]["runtime_revision"] = revision
    report["runtime_release_receipt"]["runtime_revision"] = revision
    metadata = _metadata(expected)
    metadata["status"]["traffic"] = [{"revisionName": revision, "percent": 100}]
    uri = expected["expected_report_prefix"] + "/2026-10/20261013T115958Z.json"
    rev_hash = recovery.sha(revision)

    if bad_case == "bad_keys":
        monkeypatch.setattr(recovery, "_seal_secret", lambda *_: pytest.fail("invalid key must not seal"))
        with pytest.raises(recovery.RecoveryError, match="recovery_keys_invalid"):
            recovery.seal_primary_values("rev-a", "rev-b", {"target_id": "t"}, {"publisher": {"key": "bad", "key_id": "k"}})
        with pytest.raises(recovery.RecoveryError, match="revision_update_not_required"):
            recovery.seal_primary_values("same", "same", {"target_id": "t"}, {})
        with pytest.raises(recovery.RecoveryError, match="invalid_revision_input"):
            recovery.seal_primary_values("", "rev-b", {"target_id": "t"}, {})
        return

    if bad_case == "hash":
        rev_hash = "0" * 64
    elif bad_case == "split":
        metadata["status"]["traffic"] = [{"revisionName": revision, "percent": 50}]
    elif bad_case == "empty_traffic":
        metadata["status"]["traffic"] = []
    elif bad_case == "null_percent":
        metadata["status"]["traffic"] = [{"revisionName": revision, "percent": None}]
    elif bad_case == "metadata_service":
        metadata["metadata"]["name"] = "wrong-service"
    elif bad_case == "same_rev":
        expected["expected_runtime_revision"] = revision
    elif bad_case == "report_revision_mismatch":
        stale_rev = PRIVATE + "-prior-revision"
        report["diagnostics"]["runtime_revision"] = stale_rev
        report["runtime_release_receipt"]["runtime_revision"] = stale_rev
    elif bad_case == "no_receipt":
        report.pop("runtime_release_receipt")
    elif bad_case == "stale":
        report["summary"]["account_facts"]["observed_at"] = "2020-01-01T00:00:00Z"

    with pytest.raises(recovery.RecoveryError):
        recovery.prepare_primary(report, metadata, expected=expected, expected_revision_hash=rev_hash, uri=uri, now=NOW)


def test_main_primary_live_seals_artifact_and_verifies_readback(monkeypatch, tmp_path, capsys):
    _environment(monkeypatch, target="primary-live")
    expected = diagnostic.resolve_expected()
    report = _report(expected)
    revision = PRIVATE + "-primary-main-serving"
    report["diagnostics"]["runtime_revision"] = revision
    report["runtime_release_receipt"]["runtime_revision"] = revision
    metadata = _metadata(expected)
    metadata["status"]["traffic"] = [{"revisionName": revision, "percent": 100}]
    uri = expected["expected_report_prefix"] + "/2026-10/20261013T115958Z.json"
    key = {"key": base64.b64encode(bytes(range(32))).decode(), "key_id": "test-key"}

    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("EXPECTED_SERVING_REVISION_SHA256", recovery.sha(revision))
    monkeypatch.setenv("ACCOUNT_FACTS_RECOVERY_PUBLIC_KEYS_JSON", json.dumps({"publisher": key, "receiver": key}))
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setattr(recovery.publisher, "_latest_report_uri", lambda **_: uri)
    monkeypatch.setattr(recovery.publisher, "_load_gcs_report", lambda *_, **__: report)
    monkeypatch.setattr(recovery.diagnostic, "_read_cloud_run_metadata", lambda _: copy.deepcopy(metadata))
    monkeypatch.setattr(recovery, "_seal_secret", lambda *_: b"opaque-main-ciphertext")
    monkeypatch.setattr(recovery, "datetime", type("DT", (), {"now": staticmethod(lambda tz=None: NOW)}))

    assert recovery.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "additional_recovery_sealed"
    assert out["slot"] == "primary-live"
    assert out["expected_runtime_revision_sha256"] == recovery.sha(revision)
    artifact = json.loads((tmp_path / "additional-recovery-sealed.json").read_text())
    assert artifact["slot"] == "primary-live"
    assert artifact["expected_runtime_revision_sha256"] == recovery.sha(revision)
    assert len(artifact["secrets"]) == 3
    assert PRIVATE not in json.dumps(artifact)

    # Traffic changing between initial read and readback must be rejected.
    calls = {"n": 0}
    def changing_metadata(_):
        calls["n"] += 1
        m = copy.deepcopy(metadata)
        if calls["n"] > 1:
            m["status"]["traffic"] = [{"revisionName": "other-rev", "percent": 100}]
        return m
    monkeypatch.setattr(recovery.diagnostic, "_read_cloud_run_metadata", changing_metadata)
    assert recovery.main() == 1
    err = json.loads(capsys.readouterr().out)
    assert err["reason"] == "serving_changed_during_read"
    assert err["stage"] == "serving_readback"

    # Malformed recovery keys JSON must be reported under the sealing stage.
    monkeypatch.setattr(recovery.diagnostic, "_read_cloud_run_metadata", lambda _: copy.deepcopy(metadata))
    monkeypatch.setenv("ACCOUNT_FACTS_RECOVERY_PUBLIC_KEYS_JSON", "{not-json")
    assert recovery.main() == 1
    err_line = capsys.readouterr().out
    assert "stage=sealing" in err_line


def test_workflow_contract_pins_primary_live_option_and_secret_bindings():
    from pathlib import Path
    import yaml

    wf_path = (
        Path(__file__).resolve().parents[1]
        / ".github" / "workflows" / "prepare-additional-account-facts-recovery.yml"
    )
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    on_block = wf.get("on") or wf.get(True)
    options = on_block["workflow_dispatch"]["inputs"]["target"]["options"]
    assert options == ["primary-live", "additional-1", "additional-2", "additional-3"]
    env = wf["jobs"]["seal"]["env"]
    for env_name in (
        "IBKR_ACCOUNT_FACTS_TARGET_ID",
        "IBKR_ACCOUNT_FACTS_PROJECT_ID",
        "IBKR_ACCOUNT_FACTS_SERVICE_NAME",
        "IBKR_ACCOUNT_FACTS_RUNTIME_REVISION",
        "IBKR_ACCOUNT_FACTS_ACCOUNT_SCOPE",
        "IBKR_ACCOUNT_FACTS_DEPLOYMENT_SELECTOR",
        "IBKR_ACCOUNT_FACTS_REPORT_PREFIX",
        "IBKR_ACCOUNT_FACTS_ACCOUNT_SELECTOR_JSON",
        "ACCOUNT_FACTS_RECOVERY_PUBLIC_KEYS_JSON",
    ):
        assert env[env_name] == f"${{{{ secrets.{env_name} }}}}"
