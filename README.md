# InteractiveBrokersPlatform

InteractiveBrokersPlatform runs US equity profiles through Interactive Brokers under dry-run, paper, and live controls. Strategy logic comes from `UsEquityStrategies`. Profiles that require snapshot or validation artifacts use `UsEquitySnapshotPipelines`.

> Investing involves risk. This project does not provide investment advice and is for education, research, and engineering review only.

## What this repository is

This repository provides the `interactive_brokers_platform` package under `src/interactive_brokers_platform/`: WSGI service entry points (`interactive_brokers_platform.main:app`), broker and portfolio adapters, order execution and reconciliation services, strategy runtime loading, and notification delivery. Strategy rules and snapshot generation live in the upstream strategy and snapshot pipeline repositories rather than inside this runtime package.

## Runtime boundary

- Loads only runtime-enabled strategy profiles exposed by the strategy package.
- Handles broker/API connectivity, dry-run checks, notifications, and deployment settings.
- Must keep credentials in GitHub Secrets, cloud secret stores, or the broker-specific secret system, never in Git.
- Should start with dry-run or paper mode before any live order path is enabled.

## Strict V2 pilot writer configuration

Set `IBKR_V2_PILOT_WRITER_NAMESPACE` and `IBKR_V2_PILOT_WRITER_GENERATION` in protected configuration. The namespace, pilot service name and generation must match the Owner-provisioned writer. Keep the namespace, service and execution marker prefix stable across revisions. A generation change requires an approved handover.

Pin `IBKR_V2_PILOT_LEASE_STATE` to QPK's exact account lease URI under `IBKR_V2_PILOT_EXECUTION_MARKER` at `account_run_lease/<account-root>.json`. LIVE and PAPER each require a separate physical account and isolated storage. The pilot holds the lease from startup checks through settlement and submission. Leases never expire. An unreadable lease blocks entry.

For approvals with `limits.books`, a scheduled LIVE or PAPER execution can take over a held execution lease at least 65 minutes old. Both calls must use the same service, Gateway host and port, and client ID. The holder records a digest of the configured connection alongside the instance ID. Older records without the digest, other purposes and approvals without books stay blocked.

The caller checks its open broker connection, conditionally replaces the exact held lease without releasing it, then rewrites and verifies the baseline, capital and signal at new generations. It then requires an answer from the Gateway on its own connection and checks the journal before normal work. If the fence or connection check fails after takeover, the new lease stays held. A later scheduled call can try once it meets the same conditions. Normal observation gap limits and loss locks still apply. Takeover leaves outstanding attempts and reservations for normal settlement.

Set `IBKR_V2_PILOT_ACCOUNT_TYPE=cash` and the approved `IBKR_V2_PILOT_MAX_OBSERVATION_GAP_SECONDS` in whole positive seconds. Give each account separate `IBKR_V2_PILOT_BASELINE_STATE` and `IBKR_V2_PILOT_SIGNAL_STATE` GCS objects. Include the other account's `baseline_state` and `signal_state` in `IBKR_V2_PILOT_PEER_NAMESPACE_JSON`. Keep these objects separate from all other pilot and legacy storage.

Registration requires an empty broker day, no working orders and no journal attempts. Measured NAV must be within the approved P&L tolerance. The approved initial NAV sets the loss basis, high-water mark and OD-12 net deposits. Registration creates `pilot-signal-state.v1` only if absent. Day roll uses current broker `NetLiquidation` to advance HWM and OD-12 once per session before publishing the new baseline. The reconciled Flex close sets the daily loss baseline.

Supply `TIINGO_API_KEY` through protected configuration. Use the `build_scaling_reader` and `plan` ports from `PilotWiring.signals(now)` together. The execution signal date is the previous XNYS session. Portfolio inputs end at the last completed month's final XNYS close. Registration pins that portfolio. Each subsequent month open updates it during day roll.

The first execution plan after a new registration uses the current monthly portfolio. Under the account lease the pilot replaces the pending `initial_build` marker with the execution date, or removes it if the session already has a monthly rebalance. Observation only previews the plan. The first order still follows the one-share smoke rule. Repeated calls can work the same rebalance during that session. The next roll ends eligibility even if orders were incomplete. The next scheduled rebalance is the first session of the next month. Existing checkpoints without the marker keep their monthly schedule.

Each execution call binds one signal checkpoint and policy for planning. The pilot verifies rebalance decisions against adjusted closes and reuses successfully loaded history for the same trading day in process memory. Missing history or a changed decision blocks trading. The pilot uses the observed NAV and the selected source's buy limits for the whole-share fallback. All targets still require pilot limit approval. Other sessions check account health and plan zero orders without fetching history or changing regime.

Supply the protected `IBKR_FLEX_TOKEN`, numeric Activity query ID `IBKR_FLEX_QUERY_ID` and a distinct numeric `IBKR_FLEX_TRADE_CONFIRMATION_QUERY_ID` to the pilot service. Status callers need only their OIDC token. Both XML queries must cover only the pilot account. Configure execution detail, US Eastern times, execution IDs, trade dates, symbols, sides, signed quantities, prices and USD commissions for trade confirmations.

Each execution call fetches one verified Activity report before opening quotes and reuses it for every snapshot. If the report is unavailable, the call returns `PILOT_FLEX_UNAVAILABLE` without recording an observation. The next observation still checks the elapsed gap. Flex requests are at least seven seconds apart, because IBKR allows one request per second and ten per minute for each token. For both Flex queries, error 1019 triggers another GetStatement on the same reference for up to one minute. A failed read logs one `pilot_flex_failed` line with the IBKR error code if available. IBKR answers HTTP 403 to Cloud Run addresses. Set `IBKR_FLEX_TLS_RELAY=<private-ip>:<port>` to a TCP relay on the Gateway host that forwards only to `ndcdyn.interactivebrokers.com:443`. TLS and certificate checks stay end to end, so the relay cannot read the token or the report. Without the setting, the service connects directly.

Registration and day roll check historical execution coverage before opening quotes and then sample the Gateway through the current observation. A fresh Gateway connection covers only the period since New York midnight. Supply complete Flex trade confirmations for the gap from the prior NYSE close or evidence of uninterrupted Gateway coverage. Without either source, registration and roll require Owner review.

The pilot accepts a final Trade Confirmation response with `type="TC"` or `type="TCF"`, one `FlexStatement` whose `status` attribute is either `"Final"` or omitted (live IBKR Flex XML omits `status`; any explicit non-`"Final"` status is rejected), its `fromDate`, `toDate` and `whenGenerated`, and a `TradeConfirms` section. Verify that the configured source supplies this evidence before relying on it. A successful download or a generation time alone cannot establish completeness. The query must include the next booking date for overnight executions after 20:00 ET. Any execution since the cutoff blocks registration and roll.

Activity Flex requires `status="Final"` or omitted `status` (rejecting any explicit non-`"Final"` value) on the `FlexStatement` and each section used for reconciliation, including `AccountInformation`, `StmtFunds`, `CashTransactions`, `CorporateActions`, `Trades`, `OpenPositions`, `EquitySummaryInBase` and `CashReport`. LIVE accounts require `CASH` capability; dedicated `DU*` PAPER accounts (`DU[A-Z]?[0-9]+`) accept `CASH` or `MARGIN` capability while enforcing `PILOT_SETTLED_CASH` and `PILOT_CAP_LIMIT` zero-borrowing guards. A provisional close blocks recovery even with continuous Gateway coverage. From the previous baseline observation until the cutoff, each overlapping confirmation must match the reconciled Activity execution ID, signed quantity, price and commission.

Pin `IBKR_V2_PILOT_FUSE_URI`, `IBKR_V2_PILOT_FUSE_SPEC_DIGEST` and `IBKR_V2_PILOT_FUSE_PRODUCER_VERSION`. The approved limits supply the matching URI, XNYS calendar version and maximum age in whole seconds. The FUSE producer must read the current object, reject `generated_at` at or before the stored timestamp and use a generation-matched compare-and-set (CAS). Repeat the read and comparison on every retry. The reader remembers the latest timestamp only within its process.

When two publishers read the same generation, a pending healthy write can win the CAS after the guard records a stop. That evidence expires at the earlier of `generated_at + max_fuse_age_seconds` and the XNYS session close. Execution reads the QPK guard directly and blocks on review or active latches regardless of the FUSE result.

Set `IBKR_V2_PILOT_STOP_OBJECT` to a separate protected GCS object for each service. Use the PAPER URI for the PAPER peer's `stop_object` in LIVE configuration. Each object contains exactly three JSON fields. Set `schema_version` to `pilot-paper-permit.v1` for PAPER or `pilot-live-permit.v1` for LIVE, `stop_revision` to a positive integer and `enabled` to a boolean. The permit writer must read the current object, increase `stop_revision` and use a generation-matched CAS on every write, including retries. Never delete and recreate the object.

The LIVE execution route requires a valid permit object URI. LIVE placement and cancellation require both the enabled permit at the original generation and the enabled console runtime control at the original revision. The final check after the last storage write also verifies the central halt marker, writer authority and session. A failed read or a refusal blocks the broker call. A refused cancellation keeps its claim and leaves the working order reserved for reconciliation. PAPER uses only its own permit and blocks submission on a disabled permit, failed read or generation change.

The first execution entry on a later trading day reconciles the account and checks losses without placing orders. It needs an Activity Flex report through the prior NYSE close with execution commissions, ending USD cash, summary positions with unrealized P&L, equity for each session, funds, cash events and corporate actions. QPK verifies each close in sequence. Only the approved next-session proof can clear a prior daily loss lock. A close below the daily limit does not stop the roll, because that limit ends with its session. The new session starts from the verified close. A cumulative lock under a single-step approval requires Owner re-authorization. After QPK confirms today's opening baseline, the roll checks the current broker sample for daily and cumulative losses before publishing that baseline. A rebound cannot clear a loss lock. An unresolved observation or a whole-day block from earlier observations prevents day roll and requires Owner reconciliation. On `PILOT_BASELINE_OWNER_REVIEW_REQUIRED`, preserve all objects and review the broker and journal evidence before retrying. An uncertain registration, roll, renewal or re-authorization write leaves the account lease held. The lease also stays held if a risk stop cannot be confirmed in either the capital state or the journal, or if a roll stops after requesting NAV and before recording the final observation. If the scheduled takeover conditions above do not apply, stale release requires Owner approval after the old revision has been deleted, all its instances have stopped and the account has been reconciled. Use only `v2_pilot_registration.release_stale_pilot_lease(...)` for stale release. It rewrites the baseline, capital and signal objects at their current generations before releasing the lease, so a pending write from the old holder cannot commit later. Never call QPK `release_stale` directly for a pilot account. If the release refuses, keep everything as is, re-reconcile and start a fresh release. Do not fall back to a bare QPK release. Never recapture over history.

### Pilot services and Scheduler

Use one private Cloud Run service per physical cash account with maximum instances set to **1**, a positive Gateway client ID and a pinned `strategy_release` in `RUNTIME_TARGET_JSON`. Each service exposes only its pilot routes. The registration, re-authorization, execution, observation and status switches default off and accept only the exact value `true`.

| Setting | PAPER service | LIVE service |
| --- | --- | --- |
| `IBKR_V2_PILOT_SERVICE_NAME` and Cloud Run `K_SERVICE` | `pilot-paper` | `pilot-live` |
| `IB_GATEWAY_MODE` and `IB_GATEWAY_PORT` | `paper`, 4002 or 7497 | `live`, approved non-PAPER port |
| Runtime target `execution_environment` | `paper` or `dry_run` | `live` |
| `IBKR_V2_PILOT_ACCOUNT_ID` | Sole PAPER account in the group | Sole LIVE account in the group |
| `IBKR_V2_PILOT_OIDC_AUDIENCE` | PAPER service URL | LIVE service URL |
| `IBKR_V2_PILOT_CALLER_SUBJECTS` | PAPER Scheduler invoker's OIDC `sub` | LIVE Scheduler invoker's OIDC `sub` |
| `IBKR_V2_PILOT_OPS_SUBJECTS` | PAPER ops invoker's OIDC `sub` | LIVE ops invoker's OIDC `sub` |
| `IBKR_V2_PILOT_STATUS_SUBJECTS` | PAPER status reader's OIDC `sub` | LIVE status reader's OIDC `sub` |
| `IBKR_V2_PILOT_STATUS_ENABLED` | Enable status collection | Enable status collection |
| `IBKR_V2_PILOT_SETTLE_ONLY` | Observe and settle during a permit stop | Observe and settle when either control refuses |
| `IBKR_V2_PILOT_REGISTER_ENABLED` | Enable only during registration | Enable only during registration |
| `IBKR_V2_PILOT_REAUTHORIZE_ENABLED` | Enable only for Owner recovery | Enable only for Owner recovery |
| `IBKR_V2_PILOT_REGISTRATION_CANDIDATES` | `gs://<bucket>/paper-candidates/` | `gs://<bucket>/live-candidates/` |
| `IBKR_V2_PILOT_OBSERVE_REPORTS` | `gs://<bucket>/paper-observations/` | Unset |
| `IBKR_V2_PILOT_RECEIPTS` | `gs://<bucket>/paper-receipts/` | `gs://<bucket>/live-receipts/` |
| `IBKR_V2_PILOT_OBSERVE_ENABLED` | Enable before execution | Off |
| `IBKR_V2_PILOT_PAPER_ENABLED` | Enable after reviewing observation | Off |
| `IBKR_V2_PILOT_LIVE_ENABLED` | Off | Keep off until explicit Owner approval |

Restrict `roles/run.invoker` to the service's Scheduler, ops and status reader identities. Execution, FUSE and PAPER observe accept only `IBKR_V2_PILOT_CALLER_SUBJECTS`. Registration and re-authorization accept only `IBKR_V2_PILOT_OPS_SUBJECTS`. Only subjects in `IBKR_V2_PILOT_STATUS_SUBJECTS` can call `/v2-pilot-status`.

Use comma-separated OIDC subjects without spaces or empty entries. Enabling registration or re-authorization requires the Scheduler and ops lists. Enabling status requires all three lists. The service refuses to start if a required list is missing, a configured list is malformed or any subject appears in more than one list.

Use the caller's Google OIDC token with the destination service URL as audience, excluding the route path. Send `POST` with `Content-Type: application/json`, body `{}` and no query parameters. Set the time zone to `America/New_York` and retries to **0** for every job.

### Owner registration

Call `POST /v2-pilot-register` with the ops identity and JSON `{}` for each Owner-directed step. Capture and confirmation both use read-only Gateway connections. Keep execution switches off. Set `IBKR_V2_PILOT_REGISTER_ENABLED=true` and configure isolated, create-only candidate and receipt prefixes with trailing slashes. Keep both prefixes separate from approvals, reports, both accounts' state and legacy storage.

Complete both calls in **one regular XNYS session**. Registration can include the first session of a month.

1. Leave `IBKR_V2_PILOT_REGISTRATION_SHA256` unset and call the route to capture. The response contains only the status and SHA-256 digest.
2. Review the exact bytes under `IBKR_V2_PILOT_REGISTRATION_CANDIDATES`. Check the bound account, session, NAV, tier, HWM and OD-12 decision. Check that `initial_build` is `pending`, the signal checkpoint names the last completed month end and the weights match the monthly rule. To establish the prior regime, capture checks earlier month ends in reverse order using each date's trailing SPY window. The first month end where both possible prior regimes give the same result determines the prior. Capture fails if the available history cannot establish it.
3. If approved, copy those bytes unchanged to `pilot-baseline-registration.v1` under `IBKR_V2_PILOT_APPROVAL_PREFIX`. Verify the digest and pin it in `IBKR_V2_PILOT_REGISTRATION_SHA256`.
4. Call the same ops route again to register. Check for `completed` and review the full receipt under `IBKR_V2_PILOT_RECEIPTS`. Disable the registration route and retain the digest for subsequent cycles.

Registration never places orders. An existing baseline returns HTTP 409 `already_registered` unless a pinned successor names the stored cap. In that case the route can only renew the existing guard. If initialization was interrupted, preserve the objects for Owner review.

### Pilot approval manifest

The Owner controls the protected deployment revision and the documents under `IBKR_V2_PILOT_APPROVAL_PREFIX`. Together the following pins form the approval manifest. Retain the revision, the exact approved files, the strategy release identity and the Owner's approval evidence. Each file pin is the lowercase SHA-256 of its original bytes.

| Deployment pin | Approved value |
| --- | --- |
| `IBKR_V2_PILOT_CAP_SHA256` | `pilot-live-cap.v1` |
| `IBKR_V2_PILOT_LIMITS_SHA256` | `pilot-execution-limits.v1` |
| `IBKR_V2_PILOT_REGISTRATION_SHA256` | `pilot-baseline-registration.v1` after capture |
| `IBKR_V2_PILOT_REAUTHORIZATION_SHA256` | `pilot-reauthorization.v1` for explicit cumulative loss recovery |
| `IBKR_V2_PILOT_WINDOW_POLICY` | `xnys-close-minus-30m-v1` |
| `RUNTIME_TARGET_JSON` | Pinned `strategy_release` for this service |

For an optional DBMF allocation, the Owner includes `"trend":{"symbol":"DBMF","base_bps":1000,"max_bps":1000,"shy_floor_bps":1500}` in the account's `pilot-execution-limits.v1`. Omit `trend` for the core alone. Include DBMF and SHY in the approved products, contract pins and per-symbol limits. Add the identity mapping `DBMF` to `substitution_table` and recompute `substitution_digest`. Verify both `trend` and `substitution_digest` in the new registration candidate. Signal history and `initial_signal.weights` cover only the core.

At initial build and monthly rebalance the pilot transfers up to 10% of NAV from the scaled SHY target to DBMF. Only SHY above 15% is available, including in the simplified portfolio. This can spend part of the scaling cushion. DBMF counts as risk. Set `IBKR_V2_PILOT_TREND_OFF=true` to stop the transfer. Keep the approved terms and quotes in place. The next eligible rebalance targets zero DBMF under the usual order limits and trading band.

For the optional two-step schedule, sign both complete limit sets together. Set `automatic` to `monthly-step-down-cash-reduce-after-expiry.v1` in the cap, supply two numbered `steps`, set `current_step` to 1 and sign their sum as `combined_max_loss`. The execution limits include `books` (full, optionally simplified) and a complete `lower_limits` document for step 2, `CAPITAL_PRESERVATION`. Both name the same cap digest. The pilot selects an approved book after the SHY transfer and saves the choice before claiming an order. The whole-share deviation limit includes idle cash and is 10 percentage points.

The schedule expires no later than the first signing anniversary. The first maximum loss or full drawdown blocks buys until a verified subsequent monthly opening can select step 2. A second breach ends risk taking, including while waiting. Expiry permits observation, settlement and verified reductions. Renewal preserves the active step, losses and peaks. Set the protected `IBKR_V2_PILOT_IMAGE_SHA256` to the deployed image digest (64 lowercase hexadecimal characters) for both registration and execution. A new image, release or cap requires a separately approved `pilot-successor.v1` pinned by `IBKR_V2_PILOT_SUCCESSOR_SHA256` after draining the predecessor. Preserve the original account root and registration. The cumulative re-authorization procedure below applies only to single-step approvals.

For this schedule, include native transaction IDs, USD amounts, dates and activity codes for deposits, withdrawals and conversions in final Activity reports. Retain order references, broker order IDs, commissions, corporate actions and per-session equity. Use USD-specific account values and separate cash components for a mixed-currency account. Unverified changes suspend new orders. The pilot reconciles manual trades at close, excludes outside holdings from sizing, and covers negative USD cash with bounded sales starting with SHY. Deposits wait in cash until an eligible monthly rebalance. Equity above the signed ceiling and proceeds after END stay in cash.

Single-step initial approvals, renewals and re-authorizations require `signed_at <= now < valid_until` and at most 90 days from signing to expiry. The Owner signs exactly one source in `allowed_quote_sources`. Both sources require `max_half_spread_bps` of 10 and `max_clock_skew_seconds` of 2. Half-spread in basis points is `(ask - bid) / (ask + bid) × 10000` using the raw book.

| Approved source | IB data type | `max_quote_age_seconds` | `max_limit_deviation_bps` | Buy limit | Sell limit |
| --- | --- | --- | --- | --- | --- |
| `["feed"]` | 1 | 10 | As approved | Ask | Bid |
| `["delayed"]` | 3 | 1200 | 125 | Ask × 1.01, rounded up to a cent | Bid × 0.99, rounded down to a cent |

For `feed`, the pilot uses broker-timestamped tick-by-tick BidAsk quotes. RTTradeVolume prints are optional diagnostics. For free `delayed` quotes, the Owner must sign the delayed limits and pin that document. The pilot requires confirmed type 3, a positive bid and ask and the last trade timestamp (tick 88) for each pinned contract. It accepts informational code 10167. A different type or a lost stream invalidates the capture. A crossed book blocks the current check.

The delayed book time is the latest local bid or ask receipt time minus 900 seconds. The book and last trade must both fall within today's session. The last trade can be at most 2,700 seconds old. The broker clock uncertainty counts toward both ages. A quiet symbol needs no repeated callback while those checks pass. The heartbeat uses the current observation time for a healthy delayed stream. The pilot checks limit deviation against the raw midpoint for both sources.

### Renew the same approval

1. Pause the account's Scheduler jobs and wait for all in-flight calls to finish. Check the lease and outstanding orders. Preserve the account binding, registration digest, state and journal paths, writer namespace and generation, and lease path.
2. Read the current guard digest from protected state. Archive the original cap text under the approval prefix as `pilot-live-cap.v1.<digest>.json`. Use QPK's canonical `pilot_cap_record_digest` for this name and for the successor's `replaces`.
3. Sign a successor with later signing and expiry times. Keep the approval ID, step, full capital and loss schedule, tier and execution terms identical. Update the limits' `cap_record_digest` to the successor's canonical digest and match both timestamps. For two-step approvals update the same fields inside `lower_limits` and pin a drained successor binding. Write the files and switch their byte pins in one deployment revision.
4. For PAPER, run the paused observe job and verify the report and guard. For LIVE, enable registration for one ops call during the session, then disable it. Verify LIVE by protected state readback. Check that only the guard digest and signing time changed. All baselines, locks, turnover, fills and reservations carry forward.
5. Resume Scheduler after verification. On failure or uncertain publication, keep the jobs paused and read back state before any retry. A normal execution call can also apply the transition under the lease and continue through its usual order checks.

### Re-authorize after cumulative loss

1. Pause execution, wait for in-flight calls and disable the LIVE runtime permit or PAPER permit. Recovery requires a confirmed LIVE stop or a valid disabled PAPER permit. Archive the predecessor as for renewal. If the saved baseline is from an earlier session, supply final Activity Flex for every intervening close and the required execution coverage. A renewal cannot clear the cumulative lock.
2. The Owner signs a successor after the lock time with a new `approval_id`, the same binding and step, and equal or lower ceilings. Preserve historical initial NAV. Update the limits and write the Owner's evidence as `pilot-reauthorization.v1` under the approval prefix. Its JSON object contains exactly `schema_version` set to `pilot-reauthorization.v1`, the new `approval_id`, the successor's canonical `cap_record_digest` and the approved `max_loss_reapproval` reference from the limits.
3. Deploy `IBKR_V2_PILOT_APPROVAL_ID`, both file pins and the evidence pin together. Set `IBKR_V2_PILOT_REAUTHORIZE_ENABLED=true`. Call `POST /v2-pilot-reauthorize` with the ops identity, JSON `{}`, no query and zero retries. Recovery requires a regular NYSE session and fresh broker facts. Outside the session the route returns `skipped`. Under the lease it reconciles prior closes and checks current losses before applying the Owner approval. Only then can the normal day proofs advance the baseline and clear a prior daily lock. Recovery cannot place, cancel, reserve or release orders. Once the cross-session NAV request starts, any failure before approval and day roll both complete leaves the lease held for Owner review. A later price rebound cannot replace that observation.
4. Verify the protected receipt and read back the successor and cleared cumulative lock. A `completed` receipt can still list daily locks or other stops. Preserve them and reconcile any outstanding reservations separately. Disable the route. Only after all remaining stops are resolved may the Owner separately re-enable the applicable permit and resume execution.

### Recurring pilot jobs

| Job | Service and path | Monday through Friday, ET | Cron |
| --- | --- | --- | --- |
| FUSE | Each service at `/v2-pilot-fuse` | Every 5 minutes from 09:00 through 16:59 | `*/5 9-16 * * 1-5` |
| Observe | PAPER at `/v2-pilot-observe` | 09:45 | `45 9 * * 1-5` |
| Roll, settle or execute | PAPER at `/v2-pilot-paper` or approved LIVE at `/v2-pilot-live` | Every 5 minutes from 10:00 through 15:55 | `*/5 10-15 * * 1-5` |

Schedule one execution job per service. The first call rolls a prior-session baseline forward and returns. Each later call can place one order or request one cancellation. A call that releases a reservation may continue to order selection only if the journal proves a complete fill of today's order for the same signal, allocation and profile. All other releases end the call. Set the approved `IBKR_V2_PILOT_MAX_OBSERVATION_GAP_SECONDS` to 1,200 seconds to tolerate two consecutive missed calls. A longer gap stops the account for Owner review. Below about 660 seconds, one missed five-minute call does that. Overlapping calls return HTTP 409.

With `IBKR_V2_PILOT_SETTLE_ONLY=true`, a disabled or unreadable permit at entry selects settlement for the entire call. A LIVE runtime-control refusal does the same. The execution route must already be enabled. Other values preserve the ordinary refusal. Under the writer lease, scheduled calls continue risk observations, verify fills and terminal orders, release proven reservations and roll cleared days. They cannot plan, reserve, request a grant, place or cancel. An order already at the broker can still fill. The observation gap limit still applies.

An Owner cancellation can settle with independent terminal proof. Cancelling the first one-share order externally still requires smoke review before trading can continue. A DAY order expiring after the last observation can leave a pending reservation that blocks day roll. An empty broker book alone cannot release it.

New placements and re-quotes stop 30 minutes before the XNYS calendar close. On a regular day the cutoff is 15:30 ET and the last scheduled placement opportunity is 15:25. On a half day with a 13:00 close the cutoff is 12:30 ET and the last opportunity is 12:25. Calls continue to observe and settle through 15:55 or 12:55 respectively. Calls outside the session skip.

Before requesting NAV, execution and day roll require at least one second of remaining lifetime for every captured quote and every delayed last trade. A timeout reading positions or insufficient quote lifetime before the NAV request blocks that call without recording a loss observation gap. The next sample still checks the elapsed gap.

The pilot first captures books for observation, settlement and a preliminary plan. If commissions are missing, it records each loss observation and refreshes the books after each wait. Only a plan with an order triggers a second capture. The pilot closes the first streams. For `delayed`, it opens one streaming request per contract together, without snapshots, batching or a pacing wait. For `feed`, it waits up to 15 seconds for per-contract pacing before timing the next capture. It uses at most four concurrent tick-by-tick streams. The last batch prioritizes the proposed symbol, then held symbols, and stays open through placement.

The second capture supplies a fresh account snapshot and the plan that authorizes a reservation. After a complete fill, this plan must match the filled allocation to continue. Missing commissions now block placement without another wait. Reservation requires five seconds of remaining quote lifetime. If the oldest book exceeds 5 seconds for `feed` or 1,195 seconds for `delayed`, `PILOT_QUOTE_TIME` blocks the order without consuming a claim, reservation or submission attempt. After the final permit read, the pilot recalculates the decision locally from the latest cached books and final account facts. Each book must still meet its source's age limit. Prices may move if the decision and limits still hold. The pilot keeps the original order price and quantity.

On both PAPER and LIVE, the first order must be a one-share smoke BUY at the selected source's buy limit. All checks and limits apply. Only the dispatching call records `smoke: true` in protected evidence. An exact terminal one-share fill permits the ordinary remainder, possibly in the same call that settles the fill. The account smoke history persists across trading days.

The pilot claims each opportunity after reserving capital and before requesting a submission grant. The first smoke claim uses the account root and a separate `<day-key>/<symbol>/smoke` marker. Later attempts append `/2` through `/100` to both keys. The pilot checks smoke history before the second capture. Each earlier claim needs proof of non-submission or a terminal QPK resolution of `Cancelled` or `ApiCancelled` with zero shares filled and a matching cancellation request recorded by the pilot. An end-of-day request also qualifies. A full one-share fill after a cancellation request completes the smoke test. Ordinary children have a separate limit of 20 create-only markers per symbol and date pair at `<day-key>/<symbol>/<seq>`. The first ordinary marker freezes the side and full remaining share count. The pilot skips opposite-side orders and never increases that total when prices move.

Before allocating cash, the pilot takes the smallest of the current whole-share delta from frozen weights, the unused part of the frozen share count and the shares that fit the approved order limit. The whole-share decision, share targets and no-trade band use the buy limit for either side. Delayed child sizing also uses that buy limit. The capital check values each holding at the higher of its cost and the buy limit. Buy budgets use the actual buy limit and skip an unaffordable child in full. The sell reservation still uses the higher of the order limit and raw ask. Working orders still consume cash and shares. The pilot checks the quantity and the rounded notional bound again before placement.

A delayed limit can rest when the market has moved beyond the buffer. The original price and quantity stay fixed while the order works. Before the cutoff, a smoke order or ordinary child with shares still open becomes eligible for cancellation more than 300 seconds after broker acknowledgement. Partial fills do not restart the clock. The pilot skips receipts without an acknowledgement time. It verifies the working order against the numbered claim and checks all stops before recording a single cancellation request. LIVE repeats the checks after recording the request. Only a `sent` outcome in `pilot_cancel_outcome` lets a terminal cancellation support a smoke retry or a replacement order. A `not_sent` or missing outcome cannot authorize either action.

The pilot records the loss observation first. A daily or cumulative loss lock or projected loss from expected fees permits cancellation and settlement of an existing order. All other stops still apply. A FUSE trip is one of them, and the publisher trips it on a latched loss lock, so an order still resting then needs Owner review. Every new order, including a replacement, must pass the full fee and risk checks. Only a verified reducing sell can proceed under a loss lock.

From the cutoff until the close, the pilot requests cancellation of a verified working smoke order or ordinary child once, regardless of age. The same identity and stop checks apply. An existing request prevents a second send. This end-of-day cancellation is separate from the re-quote limit and ends the symbol for the day. Only a later call with independent broker proof can settle the cancellation. A reservation still pending at the next day's roll requires Owner review.

A later child requires a complete fill, a broker-confirmed cancellation requested for a re-quote, or a definitive QPK `not_submitted` result. The journal must match the owner, profile, allocation intent, sequence-specific order digest and quantity. For non-submission only, the pilot checks the intent stored on the claim. Fills and cancellations require the current allocation intent. A proven non-submission uses a sequence number and counts zero shares toward the frozen total. The cancellation settlement ends the call. A later call within the placement window uses a fresh price and subtracts all filled shares from the frozen total. An external cancellation, rejection or unproven terminal outcome prevents further children for that symbol. A `completed` receipt covers one call and can leave more orders for later calls.

- `PILOT_PLACEMENT_WINDOW_CLOSED` in protected evidence alerts means the cutoff prevented an otherwise eligible placement.
- `PILOT_REQUOTE_PENDING` in protected evidence alerts means the pilot recorded a cancellation request for a re-quote. The reservation stays in place until independent broker evidence proves the terminal outcome.
- `PILOT_REQUOTE_LIMIT` requires Owner review. Smoke orders and ordinary children share a limit of three re-quote requests per symbol per trading day. On the fourth opportunity it leaves the working order in place until a fill or end-of-day cleanup. The limit applies only to that symbol. Other eligible symbols can proceed once the working order settles.
- `PILOT_CHILD_LIMIT` in protected evidence alerts means the symbol reached its 20th ordinary claim. Other eligible symbols can still proceed.
- `PILOT_WORKING_ORDER_OPEN` blocks a new submission while a previous order is working.
- `PILOT_QUOTE_PACING` blocks a premature tick-by-tick request. `PILOT_QUOTE_TIME` blocks a book outside the approved time window.
- `PILOT_QUOTE_CHANGED` means the selected symbol lacks an active stream or the local plan could no longer confirm the allocation or selection. It also blocks a smoke BUY when the latest buy limit exceeds its original limit. The pilot sends nothing and can try again on a later call with proof of non-submission. `PILOT_TARGET_MISMATCH` includes a changed child quantity or insufficient target room.
- `PILOT_RESERVATION_EXCEEDED` blocks placement if the fresh bound exceeds the reservation. A higher sell ask cannot enlarge the reservation.
- `PILOT_EXECUTION_CLAIM_DENIED` means the pilot could not claim ownership or the selected execution marker. On a create conflict the pilot reads the opportunity marker once and accepts only an exact metadata match. A marker failure after reservation leaves an unbound reservation for reconciliation.
- `PILOT_SMOKE_REVIEW` requires Owner review for a first sell, unverifiable smoke history, exhausted attempts or a smoke order with an external cancellation, rejection, inactive status or incomplete fill. Preserve every claim. Any uncertainty about broker contact blocks another smoke attempt.
- `PILOT_BROKER_ORDER_TERMINAL` reports a broker cancellation or rejection. An uncertain submission or cancellation returns `unknown` with `PILOT_RECONCILIATION_REQUIRED`. Reconcile the broker and journal before proceeding.

Enable observation first and review the protected report before enabling PAPER execution. Leave LIVE execution and its execution job off until the Owner approves. Each enabled execution route requires its own create-only receipt prefix with a trailing slash. Keep it separate from approvals, both accounts' state and any configured report prefix, even when observation is off.

Outside the regular XNYS session, execution returns `skipped` without connecting. During the session the server selects the preceding XNYS close. HTTP 200 carries a `completed` or `blocked` receipt summary with `status`, `reasons` (codes only), `signal_date` and `risk_tier`. An `unknown` receipt returns HTTP 500 with the same summary and `error` set to `execute_outcome_unknown`. The protected receipt retains the approval ID, original reasons and full evidence. HTTP 503 means execution did not start. Failure to publish the full execution receipt returns HTTP 500 with the receipt status. Reconcile before any further execution after HTTP 500. Never infer zero submissions from a missing receipt.

### Pilot call receipts

After publishing a full artifact, the service writes one create-only `pilot-call-receipt.v1` object at `<prefix>/calls/<YYYY-MM-DD>/<call_id>.json`. The date is the New York calendar date when the request arrived. The call receipt shares the artifact's bucket and prefix. Keep account identifiers out of all object paths, including candidate paths.

| Full artifact | Prefix | Call outcome |
| --- | --- | --- |
| Execution receipt | `IBKR_V2_PILOT_RECEIPTS` | `completed`, `blocked`, `unknown` |
| Observation report | `IBKR_V2_PILOT_OBSERVE_REPORTS` | `completed`, `blocked` |
| Capture candidate | `IBKR_V2_PILOT_REGISTRATION_CANDIDATES` | `captured`, `error` |
| Registration or register renewal receipt | `IBKR_V2_PILOT_RECEIPTS` | `registered`, `blocked`, `error` |
| Re-authorization receipt | `IBKR_V2_PILOT_RECEIPTS` | `completed`, `blocked`, `error` |

A successful settlement-only call records `completed` with reason `PILOT_SETTLE_ONLY`. The monitor counts it under `completed_with_alerts`. The call receipt, HTTP response and protected decision include `settle_only` with the refusing control (`permit` or `runtime`) and its state (`off` or `unavailable`). Settlement failures retain their own outcomes and reasons.

Each call receipt has a fresh UUID, even for a repeated schedule time. It records the bound service, operation, UTC `received_at`, HTTP status, public reason codes and any caught exception's class name. The `cycle_receipt_key` field references the full artifact. A valid `X-CloudScheduler-ScheduleTime` supplies `scheduled_at` for monitoring only. Missing or malformed timestamps produce null.

Requests that publish no artifact leave no call receipt. This includes session skips, busy or rejected requests, repeat registrations and failed artifact uploads. If the call receipt upload fails after publication, HTTP 200 becomes HTTP 500 with `receipt_publish_failed`. Other responses keep their status. The service never retries or reconstructs a call receipt. The independent ops monitor compares scheduled calls with stored records to detect gaps.

### Pilot status and emergency stop

On PAPER and LIVE, set `IBKR_V2_PILOT_STATUS_ENABLED=true` and configure an isolated `IBKR_V2_PILOT_RECEIPTS` prefix ending in `/`. Send `POST /v2-pilot-status` as a status reader with JSON `{}` and no query. The read uses a read-only Gateway connection and takes no account lease. It works outside trading hours, with execution stopped, FUSE blocked, a held lease or expired approval. It needs no plan, quotes or Flex preview.

The response contains `snapshot_id`, `environment`, the New York `trade_date` and `fields`. Each field has a UTC `sampled_at`, a `value` and a `reason`. An unavailable value is `null` with a fixed reason code. Samples can come from different instants.

| Field | Evidence |
| --- | --- |
| `broker_reconciliation` | `exact`, `mismatch` or `unknown` for the read-only account check |
| `working_orders`, `pilot_working_orders` | All working orders on the account and the subset matched to pilot attempts |
| `pending_reservations`, `guard_generation` | Pending pilot reservations and the guard object's generation |
| `daily_locked`, `cumulative_locked`, `review_required` | Loss locks and review flags from the guard and journal |
| `unknown_attempts`, `unresolved_attempts`, `journal_head` | Counts of uncertain and outstanding attempts, and the journal head digest |
| `lease` | `free` or `held` with the held object's generation, without holder identifiers |
| `stop` | Revision, generation and enabled flag of the service's own permit object. The LIVE console control is read from the console |
| `approval_digests`, `valid_until` | Deployment SHA-256 pins and the pinned cap's expiry |
| `latest_call` | Latest call receipt by `received_at` across configured prefixes, with prefix label, relative key and time |

Only `exact` supports resume. Status checks a stable, order-free book against the pinned baseline, guard fills and broker executions including commissions. Cash and share counts must match exactly. The NAV versus P&L difference must stay within the approved P&L tolerance, as for trading. A larger difference or a cash or position discrepancy gives `mismatch`. Missing evidence, including fills no longer available from Gateway, gives `unknown`. Status cannot apply Flex adjustments or recover a missing history.

After the read releases the strategy lock, the same request publishes the response JSON once at `<receipts prefix>/status/<trade date>/<snapshot id>.json` using create-only storage. This snapshot is the only write. Publication failure returns HTTP 500. Status produces no call receipt.

For the emergency stop double-zero check on **both PAPER and LIVE**, read two fresh status snapshots at least 60 seconds apart after the stop and the Owner's broker-side Cancel All. In both snapshots verify that `working_orders`, `pilot_working_orders` and `pending_reservations` are all zero. A missing or null value cannot confirm zero. These checks alone never authorize a restart.

### PAPER observation

`POST /v2-pilot-observe` accepts JSON `{}` with no query parameters. Each request opens a read-only Gateway connection and one set of pinned quote streams. The report shows Activity finality, trade-confirmation coverage, contract qualification, BidAsk and trade type callbacks and timestamps, Gateway error codes, and any refusal reasons. Delayed reports and protected trade decisions identify the source, type 3 and the 900-second delay. The report distinguishes local receipt time from the adjusted book time. With a registered baseline and signal checkpoint it also previews session rolls, V2 targets and proposed limit orders. A preview grants no execution authority. Only a pending, pinned renewal takes the account lease and writer authority to update the guard before preview. Ordinary previews read pilot state without a lease. Neither path can claim a cycle, reserve funds or submit orders.

A successful request returns the same JSON report it creates in protected storage. Check `status` and `reasons` even on HTTP 200. A blocked observation can still contain useful coverage and quote evidence. HTTP 409 indicates a busy strategy lock. HTTP 503 indicates a configuration, read or publication failure. When an exception causes it, the service log has one `pilot_observe_failed` line with the error type, a fixed reason code if available, and the source line. Registration failures log `pilot_register_failed` the same way.

The observation report's `book` counts depend on preview inputs. Use [pilot status](#pilot-status-and-emergency-stop) for emergency checks.

#### Owner setup checklist

1. Bind the private Cloud Run service `pilot-paper` to one physical PAPER cash account and its matching Gateway mode, port and client ID. Set maximum instances to **1**. Use `IBKR_V2_PILOT_SERVICE_NAME=pilot-paper` and the isolated account, peer, state, writer, lease and FUSE settings above. Keep execution switches off and LIVE credentials unmounted.
2. Configure `IBKR_V2_PILOT_APPROVAL_PREFIX` and pin `IBKR_V2_PILOT_CAP_SHA256`, `IBKR_V2_PILOT_LIMITS_SHA256` and the registered baseline digest `IBKR_V2_PILOT_REGISTRATION_SHA256`. Set `IBKR_V2_PILOT_WINDOW_POLICY=xnys-close-minus-30m-v1` and use the approved quote source and contract pins. Mount `IBKR_FLEX_TOKEN`, `IBKR_FLEX_QUERY_ID`, `IBKR_FLEX_TRADE_CONFIRMATION_QUERY_ID` and `TIINGO_API_KEY` from protected secrets.
3. Set `IBKR_V2_PILOT_OBSERVE_REPORTS` to an isolated prefix such as `gs://<bucket>/paper-observations/`, including the trailing slash. Give the service identity read access to the approved inputs and journal and create-only access to reports. Renewal uses the pilot's existing writer authority for the account lease and capital state. Keep both accounts' state, approvals and legacy objects outside that prefix.
4. Use the Scheduler identity for observation. Set `IBKR_V2_PILOT_OIDC_AUDIENCE` to the service URL and `IBKR_V2_PILOT_CALLER_SUBJECTS` to the Scheduler account's OIDC subject. Enable the route with exactly `IBKR_V2_PILOT_OBSERVE_ENABLED=true`. The LIVE service never registers it.
5. Configure the FUSE and observation jobs from the Scheduler table above. Review the protected report before scheduling any execution.

## Legacy V2 PAPER automated execution

This schedule is used only for existing strategy execution evidence. Before Stage A acceptance, pause it and confirm no run is in flight. Stage A uses a new dedicated paper account and the pilot entrypoint, not this schedule.

Send an authenticated `POST /v2-paper-autonomous` with JSON `{}` to the private paper service on weekdays at the New York open. Closed sessions are skipped. Under the frozen V2 Bucket A rule, only the first NYSE session after a month-end close can trade that close's signal. Other sessions check the halt, heartbeats, refreshed positions, working orders, cash and risk state, then record zero orders without changing the regime. Limit orders require real-time two-sided quotes (type 1). Buys recheck USD SettledCash through submission. The service waits up to ten seconds per order for acknowledgement. Rejection or timeout leaves the claim in flight. Verify fills separately.

Set `IBKR_V2_PAPER_AUTONOMOUS_ENABLED=true`, disable `IBKR_V2_PAPER_EXECUTE_ENABLED` and the regular runtime target, and keep the cash-only paper binding. Set `IBKR_V2_PAPER_START` to the first trading day and `IBKR_V2_PAPER_END` to the last permitted date (inclusive, YYYY-MM-DD). Supply `TIINGO_API_KEY`, `IBKR_V2_PAPER_FROZEN_NAV_USD`, `IBKR_V2_PAPER_STATE_GCS_URI`, `IBKR_V2_PAPER_CLAIM_GCS_PREFIX` and `IBKR_V2_PAPER_HALT_MARKER_GCS_URI` through protected configuration. Bootstrap requires `IBKR_V2_PAPER_ALLOW_BOOTSTRAP=true` and only applies on the start date. For an existing baseline preserve the HWM, regime, scaling state and claims.

Dry-run is the default. Only `IBKR_DRY_RUN_ONLY=false` permits simulated orders. A dry run writes no checkpoints. Missing prior completion, an interrupted claim or a failed submission requires reconciliation before continuing. Never delete a claim to retry. The separate operations job `python -m scripts.v2_paper_marker_heartbeat` can refresh only a fresh, unhalted, expiring marker with actor `owner-v2-paper-schedule`. It preserves the expiry and uses a generation precondition. The execution service needs read access only to the marker.

Pause scheduling and wait for running requests to finish before recovery. Reconcile open orders, executions, positions, settled cash and risk checkpoints. When the existing risk values can be carried forward, run `python -m scripts.v2_paper_resolve --signal-date <YYYY-MM-DD> --orders-placed <count> --confirm-reconciled` with the same state settings. Use the preceding session's signal date for each blocked run, oldest first. Use zero for a missing claim. Add `--bootstrap` only for a failed first run with an approved frozen baseline. The tool conditionally aligns HWM and scaling dates and writes `resolved_by_owner` last. Inspect all three objects after a conflict. This recovery procedure applies only to the legacy V2 PAPER route. Pilot recovery follows the separate reservation, loss-lock, reconciliation and approval contract, and after any change to the funding path, complete acceptance evidence is collected again.

## Read-only quote sampling

`POST /quote-sample` accepts an optional `{"symbols": [...]}` body and returns per-symbol bid, ask, mid-relative spread (bps), `last_update_time`, the market-data type used for the row, and subscribe-to-first-usable-quote latency. It is read-only; missing, stale, crossed, or per-symbol failed quotes are reported per symbol. `last_update_time` is the SDK's local time when it last processed a ticker data packet (`ticker.time`), not an exchange quote timestamp; a quote is stale when that value is older than the threshold.

The endpoint is paper-only: the configured IB Gateway mode and the runtime target execution mode must both be `paper`, the effective Gateway port must be a configured paper port (`4002` or `7497`; a live port such as `4001` or `7496` is refused), and `RUNTIME_TARGET_ENABLED` must not resolve true. `IBKR_DRY_RUN_ONLY` must not resolve false; when neither it nor `QSL_IBKR_DRY_RUN_ONLY` is set it defaults to true (dry-run), matching `resolve_dry_run_env`. Otherwise the endpoint refuses with 403/409.

## Direct vs snapshot-backed profiles

Direct runtime profiles can usually run from market history or portfolio state. Snapshot-backed profiles need a current artifact bundle from the matching snapshot pipeline before this platform should execute them. The platform should not invent strategy eligibility; it should consume the status and artifacts published by the strategy and snapshot repositories.

## Account risk facts in runtime reports

When account facts pass the existing physical-account selector check, the report
may include `summary.account_facts.account_risk_fact_readiness` with schema
`ibkr.account_risk_fact_readiness.v1`. This receipt describes only the snapshot
report: `scope` is `SNAPSHOT_REPORT_ONLY`, `admission` is `NOT_EVALUATED` and
`status` is `NOT_READY`. It is not an execution decision or an authorization.
`snapshot_observed_at` is the capture time, not a verified broker freshness
watermark. Fees, quantity permissions, account domain and approved budget are
`UNVERIFIED`; the order observation watermark is `MISSING`.

`settled_cash` is scoped to USD and the native `SettledCash` tag. Its status is
`MISSING`, `INVALID`, `AMBIGUOUS`, `UNVERIFIED_SCOPE` or `OBSERVED`. Only a
single valid account-values-cache row with no model code includes the value,
source method, model scope and snapshot observation time. A `CashBalance` or
settlement schedule is not substituted for `SettledCash`; observation does not
prove spendable funds or freshness.

The receipt is absent when account facts cannot be built, including missing or
invalid cash rows, or when the physical-account selector does not match. Legacy
reports can also lack it. A consumer must treat an absent receipt as
`NOT_REPORTED` and not ready; absence does not establish why the evidence is
missing. This reporting state does not alter the separate execution gate.

### Stable account-facts binding and revision policy

`scripts/publish_account_facts_from_report.py` and `scripts/publish_ibkr_flex_period_return.py`
support an opt-in revision-independent binding mode via `IBKR_ACCOUNT_FACTS_STABLE_BINDING=true`.
In `publish_account_facts_from_report.py`, omitting `IBKR_ACCOUNT_FACTS_RUNTIME_REVISION`
still fails closed unless stable binding is enabled together with either
`IBKR_ACCOUNT_FACTS_RESOLVE_SERVING_REVISION=true` or the explicit second opt-in
`IBKR_ACCOUNT_FACTS_ALLOW_UNPINNED_REVISION=true`. When
`IBKR_ACCOUNT_FACTS_STABLE_BINDING=true` and `IBKR_ACCOUNT_FACTS_ALLOW_UNPINNED_REVISION=true`
are both set with `IBKR_ACCOUNT_FACTS_RUNTIME_REVISION` unset/empty (and
`IBKR_ACCOUNT_FACTS_RESOLVE_SERVING_REVISION` off), reports are accepted for any valid
Cloud Run revision matching `<expected_service_name>-<suffix>` while preserving exact
project, service, account scope, deployment selector, account selector, and receipt
revision equality (any `runtime_release_receipt.runtime_revision` key present must be a
matching string). When `IBKR_ACCOUNT_FACTS_RESOLVE_SERVING_REVISION=true`, an empty
serving-revision lookup fails closed with `skipped:serving_revision_unavailable`.
Default legacy mode (`IBKR_ACCOUNT_FACTS_STABLE_BINDING` unset/false) keeps the exact
required `IBKR_ACCOUNT_FACTS_RUNTIME_REVISION` pin unchanged.

## Deploy safely

1. Configure secrets and runtime variables outside Git.
2. Run the workflow or service in dry-run mode.
3. Review generated orders, logs, notifications, and reconciliation output.
4. Confirm rollback steps and artifact versions.
5. Enable scheduled or live execution only after the above checks are clear. Stage A has additional limits: enable it only after architecture remediation, independent PAPER acceptance and Owner G8/G9 sign-off, and check the first day with a one-share smoke order.

## Repository layout

- `src/interactive_brokers_platform/`: importable platform package (`main.py`, `application/`, `entrypoints/`, `notifications/`, `strategy/`, and runtime support modules).
- `config/`: public non-sensitive runtime-target manifest.
- `tests/`: unit, contract, and regression tests.
- `docs/`: runbooks, design notes, evidence, and integration contracts.
- `.github/workflows/`: CI, scheduled jobs, release, or deployment workflows.
- `scripts/`: operator scripts and local helpers.
- `research/`: research configs and non-live candidate artifacts.

## QSL architecture role

- **Layer**: `runtime-platform`.
- **Responsibility**: Interactive Brokers execution runtime for US equities.
- **Owns**: IBKR connectivity, paper/live controls, account/runtime integration.
- **Consumes**: UsEquityStrategies, snapshot artifacts, QuantPlatformKit, QuantRuntimeSettings.
- **Must not**: own strategy research logic or bypass dry-run checks.

## Quick start

```bash
uv sync --frozen --extra test
uv run --no-sync ruff check --exclude external .
uv run --no-sync python scripts/check_qpk_pin_consistency.py
```

## Useful docs

- [`docs/ibkr-paper-top50-switch.md`](docs/ibkr-paper-top50-switch.md)
- [`docs/ibkr-runtime-rollout.md`](docs/ibkr-runtime-rollout.md)
- [`docs/runtime-target-manifest.md`](docs/runtime-target-manifest.md): public runtime-target manifest contract, add/remove steps, and next-phase workflow wiring boundary
- [`docs/display-names.md`](docs/display-names.md): display and notification naming configuration

## Community and security

- See [CONTRIBUTING.md](CONTRIBUTING.md) for pull request scope, local verification, and documentation expectations.
- Follow [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) for maintainer and contributor conduct.
- Report credential, automation, broker, exchange, or cloud-resource vulnerabilities through [SECURITY.md](SECURITY.md); do not open public issues for secrets or live-execution risk.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). AI assistants and maintainers follow [AGENTS.md](AGENTS.md).

## License

See [LICENSE](LICENSE).
