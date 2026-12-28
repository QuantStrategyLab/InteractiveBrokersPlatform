# Account facts and daily runtime reports

[The execution report heartbeat](../.github/workflows/execution-report-heartbeat.yml)
accepts a timer dispatch with `as_schedule` or an explicit account-facts
target. Older services still supply daily balances and positions while their
strategy schedules are paused.

## Account facts

[The publisher](../scripts/publish_account_facts_from_report.py) checks the
protected report prefix, target, account, deployment and release evidence.
Freshness uses the broker observation time. A newer wrapper cannot make an
old snapshot fresh. An empty market-closed report can be skipped only after
validation. A named report cannot fall back to another file.

Scheduled and unnamed selections use the single revision serving all traffic.
The publisher checks it again before sending. Split traffic, identity drift
or a changed revision blocks publication. Named reports use the configured
revision. Stable source identity still requires a matching report.

The receiver is `POST /api/account-facts/sync` on the configured console
origin. The account observation can include stock positions. Cash fields
are reported observations and grant no spending authority.

## Runtime activity

On the first scheduled dispatch attempt on main,
[publish_primary_day_once.py](../scripts/publish_primary_day_once.py)
resolves the selected target's daily keys. It skips closed NYSE days.
[The archive projection](../scripts/project_ibkr_runtime_daily.py) reads up
to 20 reports, assigns runs by their New York start date and checks receipts.
It records conflicts, exclusions and read failures. Coverage stays
`incomplete` even if every supplied report passes.

[The daily publisher](../scripts/publish_ibkr_runtime_daily.py) sends the
projection to `POST /api/runtime-daily/sync` using a dedicated token. It
checks the acknowledged account, target, date and observation. An ambiguous
response stays unconfirmed. Never infer that no run occurred from a gap.
