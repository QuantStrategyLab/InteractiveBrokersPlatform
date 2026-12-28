# ADR for offline governance checks

## Decision

[Engineering governance](../../.github/workflows/engineering-governance.yml)
runs the offline evidence tests separately from the Gitleaks scan and commit
message check. The scan uses the shared PrGovernance action in scan mode.
The offline job uses synthetic inputs to test the local review and scan
inspectors, the evidence gate and the scan retention helper.

## Why the jobs are separate

Local declarations can be consistent without proving that a scan covered
the change or an independent reviewer examined the exact revision.
The evidence gate returns `BLOCKED` for consistent but unauthenticated
evidence and `FAIL` for contradictions or errors. Treating either result as
approval would bypass the required checks.

A passing contract test establishes how the inspector handles its inputs.
It grants no merge, deployment or execution authority.
