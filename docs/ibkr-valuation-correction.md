# Portfolio valuation

[The portfolio reader](../src/interactive_brokers_platform/application/ibkr_portfolio.py)
matches stock positions to cached Gateway portfolio rows by account and
contract ID. The quantities and currencies must agree. The stock mark comes
from `marketValue`. Missing or invalid marks block the snapshot.
`avgCost` supplies cost information only.

Strategy equity uses cash and stock values in the trading currency. Options
are recorded separately. The reader keeps explicit USD `NetLiquidation`
as broker evidence. A `BASE` row alone cannot establish USD value.

The observation time records when the cache was read. It does not establish
when the broker last updated a price. Reported cash alone cannot authorize
a [cash-only buy](ibkr-paper-execution-admission.md).
