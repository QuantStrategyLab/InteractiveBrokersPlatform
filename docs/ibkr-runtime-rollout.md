# IBKR Runtime Rollout and Configuration

## Configuration split

Runtime configuration is split across two layers:

1. **Cloud Run / GitHub service variables**: non-secret identity and runtime overrides (`ACCOUNT_GROUP`, `IB_ACCOUNT_GROUP_CONFIG_SECRET_NAME`, `RUNTIME_TARGET_JSON`, `TELEGRAM_TOKEN_SECRET_NAME`, `GLOBAL_TELEGRAM_CHAT_ID`). Strategy defaults stay in `UsEquityStrategies` / `HkEquityStrategies`.
2. **Secret Manager (`ibkr-account-groups`)**: broker execution identity per account group (`execution_backend="gateway"`, `ib_gateway_instance_name`, `ib_gateway_mode`, `ib_gateway_port`, `ib_gateway_zone`, `ib_gateway_ip_mode`, `ib_client_id`, `service_name`, `account_ids`, and optional cross-project `ib_gateway_project_id`). Never commit real account IDs, credentials, or tokens to Git.

## Least-privilege runtime IAM

- **Secret Manager**: bind `roles/secretmanager.secretAccessor` directly on the referenced secret(s) only.
- **Compute Engine discovery**: grant `roles/compute.viewer` (or `compute.instances.get`) in the project hosting the Gateway VM so the runtime resolves the internal IP by instance name.
- **GitHub Actions**: authenticate to GCP via OIDC / Workload Identity Federation with zero static service account keys.

## Rollout sequence

1. Provision the protected Secret Manager account-group payload and verify the target group entry.
2. Bind least-privilege IAM roles to the dedicated Cloud Run runtime service account.
3. Configure repository/environment variables and deploy via the guarded deployment workflow (dry-run / no-traffic first, verify startup logs and readback before shifting traffic or enabling schedules).

For local preflight checks from a clean checkout:

```bash
cd /path/to/InteractiveBrokersPlatform
pytest -q tests/test_public_config_examples.py
```

## Configuration

Set these non-secret repository variables before running the affected workflows. For standalone Python commands, export the same names as environment variables. Workflows reject missing values before cloud access. The Cloud Run deploy preflight also checks the resolved `GCP_*` aliases used by authentication and deployment, in addition to the `IBKR_*` inputs. The signal-prefix allowlist is deployment validation configuration; setting it does not require syncing the service environment.

| Variable | Purpose | Required | Default |
|---|---|---|---|
| `IBKR_GCP_PROJECT_ID` | Project for platform cloud commands | Workflows using the project | none |
| `IBKR_DEPLOY_SERVICE_ACCOUNT` | Existing deploy or read identity | Workflows using this identity | none |
| `IBKR_RUNTIME_SERVICE_ACCOUNT` | Runtime identity | Environment synchronization and drift checks | none |
| `IBKR_SCHEDULER_SERVICE_ACCOUNT` | Scheduler identity | Workflows using Scheduler | none |
| `QSL_CONSOLE_BASE_URL` | HTTPS console origin without an API path | Publisher workflows | `https://example.invalid` for Python scripts |
| `QSL_DIGEST_BUCKET` | Digest and parity evidence bucket | Store and parity workflows | none |
| `STRATEGY_PLUGIN_ALLOWED_SIGNAL_PREFIXES` | Comma-separated permitted GCS signal prefixes | Plugin mount verification | none |

### Private sync bindings

The protected sync workflow accepts the required infrastructure Secret names in
`config/cloud_run_sync_secret_names.json`. The dispatch caller must forward these
same-name repository Secrets; defining their names does not create their values.
Missing bindings stop preflight before authentication. Runtime and Scheduler
identities use the existing `IBKR_RUNTIME_SERVICE_ACCOUNT` and
`IBKR_SCHEDULER_SERVICE_ACCOUNT` Secrets. No Variable fallback is used for these
infrastructure bindings. Every sync plan stays in a mode-0600 runner-private file;
subsequent steps receive its path rather than raw JSON outputs or step headers.

Candidate warmup now requires two fresh healthy revision observations separated by
a five-second poll, followed by a final fresh identity and startup-health check.
The candidate generation must be a positive integer (or its canonical decimal
string), match observedGeneration, and remain unchanged. Missing or inconsistent
generation evidence fails closed. Health-only initial and polling reads use
fixed diagnostics and a maximum 30-second timeout per read. These observations
do not make traffic promotion an atomic cloud compare-and-set operation.

### Exact configured-target candidate warm-up

Baseline capture and verification bound each service, IAM, Scheduler and revision
read to 30 seconds. A timeout fails with a fixed diagnostic that omits command
arguments and provider output. During candidate warm-up, that failure blocks
traffic promotion and enters the existing tag-removal (when tagged) and
minimum-zero cleanup; it does not retry the read or accept an incomplete baseline.

Immediately before each traffic shift, the lifecycle rereads the exact revision
and rechecks its identity, specification and startup health, including after
baseline validation. Missing, unknown, unhealthy or unreadable revision evidence
blocks promotion and enters the existing cleanup path.

Every single configured-target image path uses `scripts/cloud_run_candidate_warmup.py`
for deployment, health qualification, traffic promotion and `finally` cleanup in
one process, including non-Russell profiles such as global ETF rotation. Warm-up
requires one exact admitted configured service, image deployment with environment
sync disabled, and explicit traffic-shift approval. Non-configured paths remain
unchanged. A cold unwarmed candidate still fails closed, with guidance that an
instance must start through warm-up before startup health can be verified.
It changes no Scheduler, environment, Secret, IAM or runtime execution switch.

The candidate is deployed with `--no-traffic --tag=cand-<source-sha8>
--min-instances=1` when the service name plus the candidate tag fits Cloud Run's
46-character combined limit. When the preferred tag does not fit, the shared
policy allocates a shorter operation-bound tag if at least one character fits.
Only tag-impossible service names omit `--tag` entirely. After verifying the
unchanged no-traffic baseline, the exact-target traffic-approved lifecycle
assigns 99% to the previous revision
and 1% to the exact warm candidate, asserting the split readback before health
qualification. Promotion uses the exact qualified revision name. On failure
before promotion, cleanup recognizes only this exact split, restores the previous
revision to 100% and verifies it before resetting the minimum. Unexpected traffic
drift blocks cleanup mutations. Cleanup skips tag removal for untagged services. Short
configured service names use the tagged path. This is a **revision-level**
minimum, never service-level `--min`. Google Cloud's
**Revisions and minimum instances** section says revision minimums start when referenced in a traffic split or assigned a tag; an untagged
zero-percent revision alone does not establish startup. The untagged path retains
`--deploy-health-check` and strict fresh startup health checks after the approved
micro-split starts the revision. A Retired revision with no authentic instance
startup evidence cannot pass qualification. The tagged path retains zero-percent
serving traffic during qualification and verifies its baseline after health.
One minimum instance is billed during this warm-up window, including idle time. Missing ContainerHealthy
remains a hard denial, with bounded fresh readbacks. Raw condition readbacks
separate absent startup evidence from an observed ContainerHealthy=False probe
failure. Conditions alone do not establish log absence; the lifecycle readback
checks for instance log records when startup is unobserved and Active=False.

**Restoring zero creates another revision.** Google Cloud's **Configure
revision-level minimum instances** and `gcloud run services update
--min-instances` documentation state that this setting is immutable on a
revision. Tag removal does not change traffic percentages or the serving
revision's minimum. The script therefore removes the temporary tag when present,
updates the service template with `--min-instances=0 --no-traffic --deploy-health-check`, and
asserts that the replacement has the same image and container specification,
minimum zero and unchanged traffic. After a successful initial promotion, this
replacement is explicitly activated with **warm=99% / replacement=1%**, for both
tagged and tag-impossible services. Exact-service traffic approval covers this
second split as well as the later migration. The script checks the source at
100%, the replacement's source/run/image/minimum binding, and the split readback
before waiting. The minimum-zero exception in the health waiter is bound to this
exact 99/1 pair; it does not relax the general minimum-one warmup requirement.
The replacement must independently pass two fresh strict startup-health
observations separated by five seconds, the final fresh waiter read, and the
lifecycle's fresh identity/spec/image and continuity checks before explicit
**replacement=100%**. Ready=True/Retired, an absent or Unknown ContainerHealthy,
or the traffic reference itself is insufficient. The final serving revision is
the minimum-zero replacement. This is two revisions within one workflow run;
acceptance must acknowledge that extra revision and traffic effect before
execution. It is also an M08 deployment prerequisite.

If the second split or its health/readback fails or is interrupted, cleanup stops
at the observed distribution with `cleanup_failed`. It never automatically
restores warm=100%, repeats the split, or promotes the replacement. An ambiguous
split is read back once without replay. A separate recovery authorization must
state whether restoring the known healthy warm revision is allowed.

The initial baseline requires the actual original serving revision **and** the
service template to have revision minimum zero (an absent revision annotation
means zero). An owner-authorized minimum-zero baseline is valid; nonzero or
unknown values still block before deployment. Service-level `--min=0` does not
change an immutable serving revision's `minScale=1` and cannot satisfy that
precheck. A failed cleanup is not a fresh baseline: retain its state and revision
identities; this change adds no restart/continuation entry point.

A later recovery card must pin the reviewed operator/workflow SHA separately
from the retained application source and image digest, the exact service/region
and current source/replacement identities, fresh UID/spec/digest/run/traffic and
minimum readbacks, and one bounded attempt. It must explicitly choose reuse of
an unchanged replacement or authorization to create new revisions; an ordinary
fresh deployment creates a new warm/replacement pair and is not continuation of
the failed pair. State the 99/1 effect, the 300-second qualification bound, final
100% and serving/template minimum zero, permitted health-only invocation (if any),
cost acceptance, failure disposition and first-failure stop with no replay.
Service-level minimums must also be read independently when checking idle cost.
Limit the card to the named target, satisfy protected-environment approval, and
exclude other peers, Secret/IAM/Scheduler changes and execution/risk switches.
Merging this code authorizes none of those operational actions.

The standard image workflow checks out operator scripts at the workflow run's
`github.sha` and the application at `source_commit` in `source/`. Pin both
independently: the reviewed fixed workflow ref and the approved application
source. This path always builds/pushes an image and creates a new revision pair;
retaining an application source does not guarantee the previous image digest.
Reusing an unchanged image digest or existing replacement instead requires a
separately reviewed recovery entry; the standard workflow exposes neither.

The warm revision remains immutable at configured minimum one. Once untagged and
non-serving it no longer has the tag/traffic reference that provisions its
minimum. Do not claim its revision configuration was reset to zero. A later
rollback to, or tag on, this retained revision would reactivate minimum-one cost;
include that fact in any separately approved rollback. Keep existing artifact
KEEP protection and the old serving revision for rollback; this path deletes
nothing.

Any deploy/health/traffic failure or catchable interrupt enters the same cleanup
path. Before initial promotion, cleanup preserves the old traffic and creates
only the minimum-zero replacement. After promotion, a failed replacement create,
health check, tag removal or readback makes cleanup fail loudly, prints redacted
raw service/revision readbacks and records `cleanup_failed` in the runner-private
result. It never routes to an unqualified revision, silently rolls back, retries
a deployment or reports the template value as a successful serving reset.
Minimum-one billing **may remain on cleanup failure** and needs owner response;
normal success limits it to the warm-up window. SIGKILL, lost runner and provider
outage cannot be guaranteed recoverable by a process-local `finally`. Retained
state blocks automatic replay after restart. Preserve the failed attempt and
reconcile it through the existing authorized operator path rather than rerunning
it. Cloud read/compare guards are not an atomic Cloud Run compare-and-set.

Treat deployment as successful only when all six have actual evidence:

1. Production logs no longer show the `cash_reserve_ratio` TypeError.
2. The final revision emitted a real heartbeat or snapshot; startup alone is insufficient.
3. The final minimum-zero replacement carries 100% of service traffic.
4. The prior revision no longer serves traffic and remains retained under KEEP for rollback.
5. The temporary candidate tag is absent.
6. Service-template and final serving-revision readbacks show minimum instances 0.

These are execution acceptance criteria, not claims established by offline tests.
Official references: [Minimum instances](https://cloud.google.com/run/docs/configuring/min-instances),
[service update flags](https://cloud.google.com/sdk/gcloud/reference/run/services/update),
[traffic tags](https://cloud.google.com/sdk/gcloud/reference/run/services/update-traffic),
and [revision conditions](https://cloud.google.com/run/docs/reference/rest/v2/Condition).

### Protected deployment dry-run

The manual deploy workflow defaults `dry_run` to `true`. The deployment job
selects its GitHub Environment through the repository variable
`IBKR_DEPLOY_ENVIRONMENT`, resolving its WIF credentials from Environment Secrets.
The selector must name an existing owner-protected Environment; an empty selector
fails before authentication. Set it through a separately authorized configuration
change after confirming approval and branch restrictions. Existing Environment approval and
branch restrictions must be configured independently; this workflow does not
create or modify them.

Select one exact configured service and the intended deployment controls. A
dry-run authenticates, resolves the admitted target and validates the deployment
inputs, but skips image builds, revision preparation, cloud writes, traffic,
Scheduler operations and runtime-switch result persistence. It is plan validation,
not evidence that a cloud write will succeed or that a serving revision adopted
the candidate. Missing controls or invalid targets fail validation. Notification,
runtime-switch and initial-state recovery modes require explicit `dry_run=false`.
Only a separately authorized execution may set `dry_run=false`; all existing
main-ref, admission and approval gates still apply.

### Shared revision-tag preflight

PR #976 is source-only. Peer4 is excluded from its service scope. Merging this
change authorizes no deployment or redeployment; any later deployment requires
a separate owner card naming the exact service, revision and permitted actions.

Operator entry points use `scripts/cloud_run_tag_policy.py`, a local Option B
implementation of `cloud-run-tags/v1`; QuantPlatformKit is the intended canonical
owner. The policy validates the exact resolved service name and the combined
46-character service/tag budget. It keeps a fitting preferred tag, otherwise
uses a deterministic operation-bound shortened tag. Occupied tags are refused,
including tags on zero-percent routes; a short name alone proves no ownership.
The sync plan reports `tag_preflight` without changing service identity.

Only the configured candidate warmup lifecycle accepts an exact-service warmup
traffic approval for the temporary 99/1 split when no nonempty tag fits. TCP and
maintenance-cash probes remain strictly no-traffic and refuse such a target.
Image-only and notification-only entry points validate names without acquiring
traffic authority. Existing workflow concurrency, immutable image/identity
checks, baseline readbacks and cleanup remain required. Single-use local claims
are retained after interruption and success: reconcile the existing attempt
rather than deleting a claim or replaying an uncertain mutation. Local claims
do not provide a distributed lock; provider resource-version checks and the
protected workflow concurrency boundary remain required for cloud execution.

### One-shot warm-baseline recovery entry

`scripts/cloud_run_warm_recovery.py` is a separate retained-image entry. It does
not change the ordinary protected build workflow or its minimum-zero baseline
rule. Its only baseline exception is the exact owner-card-bound warm revision at
100% traffic and revision minimum one, with service and template minima zero.
It creates **one new replacement** at revision minimum zero from the existing
service template and the approved immutable image. There is no application
checkout, build or image push. A missing digest stops before mutation; a build
requires a separate scope and the ordinary image workflow.

Run the operator code at the newly approved recovery merge, in the existing
protected execution environment after that environment's approval. Source merge,
`agent-approved`, a card file, and the `RECOVERY_PROTECTED_ENVIRONMENT` variable
are not operational approval. The variable binds the runner's environment name;
it does not implement or bypass the hosting platform's environment gate. The
manual-only `recover-cloud-run-warm.yml` workflow uses the existing protected
environment and existing workload identity. It accepts only a protected GCS card
locator and its owner-approved SHA-256 checksum, masks both before use, downloads
the card privately and verifies its exact bytes/operator/environment before
execution. Dispatch at the approved operator merge; do not dispatch the ordinary
build workflow. Native environment approval remains required, and workflow reruns
are refused. The protected job invokes:

```bash
RECOVERY_PROTECTED_ENVIRONMENT='<approved-environment>' \
  uv run --no-sync python -m scripts.cloud_run_warm_recovery \
  --card /protected/recovery-card.json --attempt /protected/unique-attempt.json
```

The card is a mode-0600 JSON file supplied through approved protected storage,
never a PR, command argument, log or public artifact. Keep its contents and the
attempt outside Git. The source checkout must have the card's exact full
`operator_commit` and no tracked modifications. Use a fresh request/attempt
identity once; do not rerun or delete an attempt file to resume. The full original
service snapshot is also a precondition: a different remote state cannot resume
an earlier operation. Any later attempt needs a fresh owner card and readback.

| Card field | Required binding |
| --- | --- |
| `authority`, `protected_environment`, `expires_at` | Explicit owner authority, protected runner environment and timezone-aware expiry, including the permitted minimum-one time/cost window |
| `scope` | Exactly `s3-only`; no other peer or service |
| `project`, `region`, `service` | One full identity from the protected S3 inventory; no wildcard |
| `operator_commit`, `source_commit` | Full operator merge and separate retained application's commit label |
| `image_digest` | Exact approved `sha256:` digest, equal to the warm revision's image digest |
| `request_id`, `replacement` | New lowercase request identity; replacement exactly `<service>-rec-<request_id>`, at most 63 characters |
| `service_snapshot` | Full fresh Cloud Run v1 service GET, including UID, resourceVersion, generation, metadata, template, spec and status; exact baseline equality is required |
| `warm` | Full fresh v1 warm revision GET, including UID, generation, source/run labels, annotations, full spec and imageDigest |
| `restore_warm_on_failure` | Exactly `true`, explicitly permitting one warm-100 compensation after an activation/promotion failure or unknown outcome, including after forward approval expiry |

The baseline must use an explicit warm-100 desired traffic row, with no tags or
latest-revision indirection. The existing template must already carry the
approved application source label, a single application container, an untagged
image repository and minimum zero. The template spec must equal the verified warm
spec, except for a revision-only container name generated for a single unnamed
container. The same comparison applies to replacement readbacks. Explicit
container names and every other field must match; frozen revision fingerprints
still include the generated name. See the [Cloud Run container name reference](https://docs.cloud.google.com/run/docs/reference/yaml/v1).
Configuration and Secret
references are copied without synchronization; runtime target continuity remains checked by
the common verifier. No Secret value, IAM policy, Scheduler, execution switch or
risk setting is changed.

Execution qualifies the frozen warm twice, five seconds apart. It then creates
the exact replacement without routing traffic to it, shifts warm=99 and
replacement=1, and allows at most 300 seconds for strict startup qualification.
Two fresh healthy observations must be separated by five seconds; Ready,
Active, ContainerReady and ContainerHealthy must each be uniquely True, with
current observed generation and unchanged revision identity/spec/digest. A
Retired or unknown result is never healthy. A final fresh check precedes the
exact replacement=100 update. No application HTTP request is sent, including to
health routes; the entry observes Cloud Run's configured startup-probe evidence.

All writes use the service's current `metadata.resourceVersion` as an optimistic
concurrency precondition. Only template name/image/minimum and the explicit
traffic rows change; the service UID, desired configuration and metadata remain
bound. Provider-generated operation/URL/creator/status annotations are excluded
from desired metadata comparison. See the
[Cloud Run v1 replaceService contract](https://docs.cloud.google.com/run/docs/reference/rest/v1/namespaces.services/replaceService).
Successful writes allow up to 60 seconds of control-plane convergence, with no
write replay. Health qualification retains its separate 300-second deadline.

After any activation or promotion failure, including an ambiguous write, the
entry reads the actual state and attempts **one distinct warm=100 compensation**.
The warm's frozen identity/spec/digest must still match the already qualified
baseline. It need not remain Active while temporarily unreferenced. Only the
original warm-100, exact 99/1, or exact replacement-100 distributions are
eligible. A confirmed write requires the exact confirmed generation and complete
desired spec, including traffic. A successor generation is admitted only for an
outstanding recovery write whose full desired spec matches its recorded intent.
An ambiguous activation cannot be declared restored from a preceding warm-100
read: the one CAS compensation must advance resourceVersion and confirm warm-100,
fencing the old write precondition. Without that evidence restoration remains
unconfirmed, including a no-op compensation with no version advance. Concurrent identity/configuration changes or unknown third-party
traffic stop compensation rather than overwrite another actor. A rejected,
interrupted or ambiguous compensation is never retried. Failure-state persistence is best-effort: a full or unwritable private volume
cannot suppress compensation, and the existing attempt claim is retained. A stale
or unreadable attempt status requires protected readback and never permits replay.
Inspect the private attempt status; `FAILED_RESTORE_UNCONFIRMED` must not be reported as restored.
A failure before activation never advances traffic or creates another revision.

Before and after execution, including a readable failure state, independent
[Cloud Run v2 services.get](https://docs.cloud.google.com/run/docs/reference/rest/v2/projects.locations.services/get)
checks service and template minimum zero. The private attempt records these
minima and the warm revision's MinInstancesProvisioned observation. Successful
final serving revision minimum zero is verified separately. An unreferenced
minimum-one revision or zero service minimum does not prove zero billing;
unknown provisioning remains unknown and no billing total is queried. All raw
provider diagnostics and credential tokens remain private and are not printed.

A later owner deploy card must pin all fields above, the exact reviewed recovery
merge, the retained image/source, fresh complete snapshots, the attempt identity
and expiry. It must explicitly approve one replacement, 99/1, the bounded health
window, replacement-100 and warm-100 compensation, with independent minimum/cost
readbacks. Exclude Peer1/Peer2/Peer4, all other services, Secret/IAM/Scheduler,
environment sync, risk/execution switches, orders, deletion and automatic retry.
Engineering acceptance does not authorize invoking this entry.

### Private recovery evidence bootstrap

`bootstrap-recovery-evidence.yml` is a manual, main-only preparatory entry in the
same protected Environment and concurrency group as warm recovery. It never
invokes recovery, changes Cloud Run, creates IAM/Secrets, or starts a warm
revision. Merging its definition does not authorize dispatch. Native Environment
approval and exact owner authority for the operator revision, target and storage
scope remain required; review and validate that Environment's protection before
any later dispatch. A missing Environment name fails before credential acquisition.
Reruns are refused.

An authorized operator supplies `IBKR_RECOVERY_BOOTSTRAP_JSON` as a protected
Environment secret, never public dispatch inputs or repository Variables. It contains
`authority`, `protected_environment`, `project`, `region`, `service`,
`warm_revision`, `source_commit`, `operator_commit`, `image_digest`, `request_id`,
`bucket_suffix`, `issued_at`, `expires_at`, and `restore_warm_on_failure`.
Identity and image fields retain the recovery-card bindings above. The operator
commit must equal the workflow checkout; `issued_at` and `expires_at` have explicit
timezones and a positive window of at most 60 minutes. The suffix is 8–32 lowercase
letters/digits, the request identity follows the recovery-card grammar, and
`restore_warm_on_failure` must be true. Keep these values private. Configuring
these bindings is a separately authorized operation, not part of publishing code.

The existing Environment workload identity needs only `resourcemanager.projects.get`,
`run.services.get`,
`run.revisions.get`, `storage.buckets.create`, `storage.buckets.get`,
`storage.buckets.getIamPolicy`, `storage.objects.create`, and
`storage.objects.get` for this entry. Scope storage permissions to the dedicated
bucket where the provider supports that restriction; bucket creation requires the
approved project scope. No role/policy is created or granted by the entry. Missing
permissions stop execution rather than trigger a grant or an alternate identity.

The script creates one dedicated regional Standard bucket with uniform
bucket-level access, enforced public access prevention, a 7-day object deletion
lifecycle, versioning disabled and soft deletion disabled. It verifies the bucket
and absence of public IAM members. Object deletion is lifecycle-managed and
asynchronous; seven days is not a precise deletion timestamp. Bucket deletion is
outside this entry. No existing bucket is adopted or repaired: creation is the
distributed single-use claim, including after runner restart. A conflict, timeout
or uncertain write stops without retry, cleanup or a second suffix. Reconcile the
original request privately before considering any separately approved new one.

Each snapshot resolves the configured project ID through Resource Manager and
validates its numeric project number. The v1 namespace must match that resolved
number or the configured ID; unknown or mismatched project bindings stop before
storage writes. Approval expiry is checked after acquiring each write token,
immediately before sending bucket or object creation.

Fresh v1 service, v1 warm revision and v2 service snapshots retain resource sizes,
scaling, billing annotations and identity/configuration privately. Stable readbacks
must match before a card is uploaded and before its receipt is retained. Only
`gs://<bucket>/s3-recovery/<request_id>/pre-warm-snapshot.json`,
`recovery-card.json` and `receipt.json` are written, with create-only generation
preconditions and exact byte readbacks. There is no public artifact, locator or
checksum output. An authorized protected read of `receipt.json` supplies the card
locator/checksum for the separate recovery gate. Partial artifacts or a missing
receipt are not success and cannot authorize recovery.

The receipt explicitly leaves regional-price and incremental-budget qualification
`NOT_PROVEN`. These snapshots are inputs to that assessment, not a price quote,
US$1 budget proof, health qualification or recovery approval. Later recovery must
verify the exact merged operator revision, valid owner time/cost bounds, private
receipt and card checksum, fresh target state and native Environment approval.
Expiry stops bootstrap writes; this entry has no compensation because it never
changes warm/traffic state. It cannot extend a prior approval or automatically
launch recovery after merge.


### Encrypted read-only warm snapshot and receipt

`read-warm-recovery-snapshot.yml` is a separate manual, main-only reader in the
existing protected Environment and retained-warm recovery concurrency group.
Only its definition is being introduced. Publication or merge does not authorize
configuration, dispatch, bootstrap, recovery, or a change of recovery operator.
The retained bootstrap/recovery operator remains the previously approved merged
operator, supplied privately in `operator_commit`; the reader's checkout is not
an operator rebinding. Native Environment reviewer protection must be read back
before any separately authorized run. Missing protection is an operational blocker.

Two protected Environment secrets are prerequisites, provisioned only under a
separate authorization:

- `IBKR_RECOVERY_READER_JSON`: `protected_environment`, `project`, `region`,
  `service`, and `operator_commit`; receipt mode additionally requires the exact
  bootstrap `bucket_suffix` and `request_id`. Keep bindings out of dispatch inputs.
- `IBKR_RECOVERY_READER_CERT_PEM`: the coordinator's trusted public X.509 encryption
  certificate. Keep its private key solely in the approved coordinator's private
  execution channel, never in Actions, repository secrets, Git, or this box.
  Verify recipient ownership before configuring the certificate. Missing or
  unusable certificates fail without an export; there is no plaintext fallback.

The workflow reuses existing WIF credentials. The reader sends only bounded GET
requests for the configured Resource Manager project, Cloud Run v1 service and
retained revision, Cloud Run v2 service, and (in receipt mode) the three exact
bootstrap objects. It never lists accounts, reads Secret Manager, writes storage,
changes IAM or Cloud Run, or invokes another workflow. Permissions needed are
`resourcemanager.projects.get`, `run.services.get`, `run.revisions.get` and, for
receipt mode, `storage.objects.get` on the exact approved bootstrap prefix.
The existing identity may have broader capabilities; this code has no cloud write
transport. Missing permissions fail rather than trigger a grant or identity change.

Snapshot mode exports current `project`, `region`, `service`, `warm_revision`,
`source_commit`, and `image_digest`, with private v1/v2 snapshots for scaling,
billing and configuration assessment. Both reads must match. Split/tagged traffic,
foreign namespaces, unexpected minimums and malformed provenance fail closed.
Authority, request identity, bucket suffix, time window and restoration decision
are owner-supplied bootstrap inputs, not facts discoverable from Cloud Run; this
reader neither invents them nor renews a TTL. Receipt mode additionally verifies
the exact receipt/card checksum, retained operator, request/target bindings and
stored/current snapshot agreement, then re-reads all three objects and current
state. Missing, changed, or invalid evidence fails. A receipt may describe an
expired approval; `READ_VERIFIED` describes evidence integrity only and is never
permission to recover. Evidence is time-bounded, not an atomic cloud transaction.

The script encrypts its in-memory JSON using OpenSSL authenticated CMS with
AES-256-GCM. It writes no plaintext evidence file and emits fixed diagnostics.
Only `warm-readback.cms` is uploaded, on success, as `encrypted-warm-readback`
with one-day requested artifact retention. The repository is public: artifact
access controls are not a privacy guarantee. Only possession of the coordinator's
private key enables decryption; encrypted artifacts must never be mistaken for
public-safe plaintext evidence. GitHub artifact retention does not revoke copies.
The coordinator downloads and decrypts only in its approved private channel,
checks the producer run/head and artifact digest, and assembles any later
bootstrap configuration privately. No plaintext, object locator or evidence
checksum belongs in an issue, PR, public log or job summary. A rerun or preexisting
local export directory is refused; concurrent approved reads cannot overwrite
one another. An interrupted/failed run uploads nothing. Pricing, recovery and
runtime qualification remain unproved and separately gated.
