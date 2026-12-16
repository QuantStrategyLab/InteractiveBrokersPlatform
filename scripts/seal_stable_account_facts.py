"""Seal the four publisher identities for the QRS environment secret."""

import base64
import json
import os
from pathlib import Path

from scripts import backup_primary_account_facts_state as backup
from scripts import diagnose_account_facts_identity as diagnostic
from scripts import publish_account_facts_from_report as publisher
from scripts.runtime_daily_mapping import resolve_daily_keys


def _rotation(*, daily_required):
    expected = diagnostic.resolve_expected()
    identity = {field: expected[f"expected_{field}"] for field in (
        "account_scope", "account_selector", "deployment_selector", "service_name",
    )}
    source_id = publisher._stable_bound_source_id(project_id=expected["expected_project_id"], **identity)
    # QRS checks the physical fields against KV before replacing any source.
    rotation = {
        **identity,
        "account_selector": identity["account_selector"][0],
        "target_id": expected["target_id"],
        "source_binding": {"kind": publisher.SOURCE_BINDING_KIND, "id": source_id},
        "daily_required": daily_required,
    }
    if daily_required:
        target_key, account_key = resolve_daily_keys(os.environ, expected)
        if not account_key:
            raise ValueError("daily_mapping_invalid")
        rotation.update(target_key=target_key, account_key=account_key)
    return rotation


def main() -> int:
    try:
        key = os.environ["IBKR_QRS_ROTATION_PUBLIC_KEY"].strip()
        if len(base64.b64decode(key, validate=True)) != 32:
            raise ValueError
        daily_targets = json.loads(os.environ["IBKR_ACCOUNT_FACTS_DAILY_TARGETS"])
        rotations = []
        for slot in (publisher.IBKR_ACCOUNT_FACTS_PRIMARY_TARGET, *sorted(publisher.IBKR_ACCOUNT_FACTS_ADDITIONAL_TARGETS)):
            os.environ["IBKR_ACCOUNT_FACTS_TARGET"] = slot
            rotations.append(_rotation(daily_required=slot in daily_targets))
        sealed = backup._seal_secret(key, backup.canonical(rotations))
        with (Path(os.environ["RUNNER_TEMP"]) / "stable-rotations.b64").open("xb") as output:
            output.write(base64.b64encode(sealed))
    except Exception:
        print("status=blocked reason=stable_rotation_sealing_failed")
        return 1
    print("status=sealed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
