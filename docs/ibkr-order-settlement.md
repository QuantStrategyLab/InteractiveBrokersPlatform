# Order settlement observations

The optional reporter tracks previously submitted orders. Its observations
cannot clear an unknown account journal entry or release a reservation.
The pilot reconciler owns pilot settlement and recovery.

## Recording an order

`IBKR_ORDER_SETTLEMENT_ENABLED` defaults to false. When enabled, the
submission adapter records intent before the broker call and captures the
order ID on return. The additional wait uses
`IBKR_ORDER_SETTLEMENT_WAIT_SECONDS` (default 5, range 0 to 30).
Zero skips the extra wait.

The private marker store keeps the original account and order identity and
successive observations. A missing ID after a crash leaves the outcome
unknown. Never match by symbol alone or resubmit to resolve uncertainty.

## Reading pending orders

[POST /settle](../src/interactive_brokers_platform/application/settlement_route.py)
takes an empty body. It requires a verified Google ID token for
`IBKR_SETTLEMENT_OIDC_AUDIENCE` and a subject listed in the comma-separated
`IBKR_SETTLEMENT_CALLER_SUBJECTS`. The runtime selects the account and orders.
It opens a read-only connection and disables trading permission probes.

- 200 returns status and counts. Open partial fills remain unresolved.
- 400 rejects a request body. 403 rejects an unauthorized caller.
- 409 indicates a disabled feature, a busy cycle or pilot scope.
- 503 reports an unknown result after a read or publication failure.

A partial fill with a cancelled remainder counts as partially filled.
A missing response cannot establish rejection or zero fills. Settlement
amends the original run's reporting. It cannot establish full coverage for
untracked orders. Ambiguous notice delivery stays unknown.
