# Notification routing

[The notification adapter](../src/interactive_brokers_platform/notifications/unified_adapter.py)
classifies cycle evidence. Routine cycles and identified pending orders
can feed the [daily digest](digest-candidates-producer.md). A broker
acknowledgement alone cannot establish a fill. A missing decision or an
incomplete list of orders cannot establish a healthy cycle.

Unknown order outcomes, halted submissions, reconciliation failures,
authentication errors and persistence failures require attention.
Keep these alerts separate from routine reporting. An explicit control
plane pause can produce a paused record without implying a trade.

The adapter stores incident and delivery evidence separately. An uncertain
send stays unconfirmed. Verify delivery before interpreting a quiet channel
as evidence of normal operation.

Telegram uses display names from QuantPlatformKit. Labels are for readers.
Keep technical account selectors, strategy profiles, release bindings and
deduplication keys independent of those labels.
