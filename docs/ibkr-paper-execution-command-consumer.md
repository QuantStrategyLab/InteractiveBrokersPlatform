# Isolated paper command verification

[POST /paper-command-consumer](../src/interactive_brokers_platform/http_routes.py)
checks delayed commands separately from ordinary rebalances. It records
proposals and reconciliation events without submitting orders.

The route requires `IBKR_PAPER_EXECUTION_COMMAND_CONSUMER_ENABLED=true`,
a disabled runtime target, dry-run mode, a paper Gateway, a paper execution
mode and cash-only execution. The command store comes from
`IBKR_EXECUTION_COMMAND_CLOUD_URI` or `IBKR_EXECUTION_COMMAND_DIR`.

The verifier checks the release and binds the command to the runtime's IBKR
platform, account scope and strategy profile before reading the Gateway.
It needs a reconciled portfolio and valid quotes. Missing or contradictory
evidence cannot justify a proposed quantity or a broker write.
