# Paper admission and cash checks

## Ordinary paper rebalances

[Paper admission](../src/interactive_brokers_platform/application/paper_execution_admission.py)
is optional. With `IBKR_PAPER_EXECUTION_ADMISSION_ENABLED` enabled, the
runtime requires `execution_mode=paper`, `execution_environment=paper` and
`dry_run_only=false`.

The gate reads `paper_execution_command` from signal metadata. It verifies
the command, embedded risk receipt, session, profile, account scope and
release. It evaluates exposure changes against current positions and quotes.
A reducing-only receipt cannot authorize increased exposure. Missing evidence
or an unsupported intent blocks admission. Reconciliation records the gate
receipts under `paper_execution_admission`.

## Cash-only equity buys

The adapter needs a completed refresh of finite `SettledCash` in the market
currency for each selected account. A cached value, buying power or projected
sale proceeds cannot supply that evidence. Missing, stale or conflicting
observations block buys. Zero or negative settled cash provides no budget.

Buys share the remaining budget after reserves. A lower qualifying balance
can reduce the quantity during preparation. A later increase cannot replenish
the spent budget. The final check still applies after qualification and
reservation. If evidence expires or becomes insufficient inside dispatch,
the consumed attempt stays unknown and requires reconciliation.

See [order observations](ibkr-order-settlement.md) for post-submission reporting.
