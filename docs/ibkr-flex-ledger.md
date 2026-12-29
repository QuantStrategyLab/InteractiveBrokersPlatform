# Activity Flex ledger

[The source adapter](../src/interactive_brokers_platform/application/ibkr_flex_source.py)
fetches Activity Flex XML and verifies the expected account scope.
When a report is pending, collection uses its original request handle.
Keep that handle, the token and the report private.

[The parser](../src/interactive_brokers_platform/application/ibkr_flex_ledger.py)
checks scope again before building an in-memory `ibkr_flex_ledger.v1` record.
It preserves statement dates, native currency, valuation, cash flows, fees,
executions and missing-data reasons. The period return requires a matching
broker-reported `ChangeInNAV.twr`. The native value is a percentage.
A missing return stays unknown. Period-end cash cannot authorize a purchase.

## Publication

[Period return publication](../.github/workflows/publish-ibkr-flex-period-return.yml)
uses separate switches for scheduled runs (`IBKR_PERIOD_RETURN_AUTO_SYNC_ENABLED`)
and explicit manual publication (`IBKR_PERIOD_RETURN_PUBLISH_ENABLED`).
The workflow runs on the first attempt on main. Its publisher checks
the configured account selectors and source bindings. Depending on mode,
it posts to the console's `/api/account-facts/period-return/sync`,
`/api/account-facts/executions/sync` or `/api/account-facts/external-flow/sync`.

A daily run also posts the net assets, cash, stocks and funds of each configured
account to `/api/account-facts/sync`. They are the balances of the statement day,
dated by the regular close in New York. The console keeps a newer reading if it
has one. This needs no IB Gateway.

[Digest cash](../.github/workflows/publish-ibkr-digest-cash.yml) writes
separate cash records for the digest. The two workflows share a concurrency
group. [Daily collection](flex-cloud-daily.md) keeps its own coverage state.
