# Daily digest candidates

QuantRuntimeSettings assembles the daily digest. The IBKR adapter supplies
private records for each target and business day. Candidate creation, storage
and delivery are separate outcomes.

## Report projection

[Digest Candidates Daily](../.github/workflows/digest-candidates-daily.yml)
runs on weekdays at 21:15 UTC and accepts manual dispatches. It and the
[heartbeat](../.github/workflows/execution-report-heartbeat.yml) call
[digest-candidates-emit.yml](../.github/workflows/digest-candidates-emit.yml).
The emitter reads existing reports and writes a temporary projection. It
does not query the broker or publish account facts.

The legacy upload step skips publication when the unified producer is enabled
or `DIGEST_CANDIDATES_GCS_URI` is unset. Otherwise, the primary slot also
requires a writer ownership check.
If the runtime owns the slot, the workflow keeps its projection local.
An inconclusive ownership check stops the upload. A missing fill count
stays unknown.

## Publication before the daily read

[The single-target publisher](../scripts/publish_digest_before_read.py)
requires `DIGEST_PUBLISH_ENABLED=true`, `QSL_ROUTINE_NOTIFICATION_MODE=daily_digest`
and `RUNTIME_TARGET_ENABLED=true`. It validates the target, report source
and private destination. It checks the uploaded record against the expected
account, target, profile and business day.

[Scheduled dispatch](../config/cloud-run-scheduled-dispatch.yaml) reads
`DISPATCH_TARGETS` and invokes jobs or service probes in parallel. A dispatch
result alone cannot confirm that a job produced a usable record. Check the
child execution and the resulting record. Keep trading and Gateway controls
separate from reporting.
