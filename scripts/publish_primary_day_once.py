"""Constrain the existing daily publisher to one configured account and trading day."""
from __future__ import annotations

import json
import os
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pandas_market_calendars as calendars

from scripts import diagnose_account_facts_identity as identity
from scripts import publish_ibkr_runtime_daily as publisher
from scripts.runtime_daily_mapping import resolve_daily_keys


def _scheduled(env):
    """The daily round is a dispatch too, so the workflow marks it explicitly."""
    return env.get("IBKR_RUNTIME_DAILY_SCHEDULED") == "true"


def preflight(env, *, today=None):
    if (env.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or env.get("GITHUB_REPOSITORY") != "QuantStrategyLab/InteractiveBrokersPlatform"
            or env.get("GITHUB_REF") != "refs/heads/main" or env.get("GITHUB_RUN_ATTEMPT") != "1"
            or env.get("IBKR_ACCOUNT_FACTS_TARGET") not in {"primary-live", "additional-1", "additional-2", "additional-3"}):
        raise ValueError("dispatch_invalid")
    raw = env.get("IBKR_RUNTIME_DAILY_BUSINESS_DATE", "")
    day = date.fromisoformat(raw)
    current_day = today or datetime.now(ZoneInfo("America/New_York")).date()
    if day.isoformat() != raw or day > current_day or (_scheduled(env) and day != current_day):
        raise ValueError("date_invalid")
    if calendars.get_calendar("NYSE").schedule(start_date=raw, end_date=raw).empty:
        raise ValueError("market_closed")
    expected = identity.resolve_expected()
    return resolve_daily_keys(env, expected)


def main():
    if os.environ.get("IBKR_DAILY_TOKEN_PREFLIGHT") == "true":
        try:
            if (os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
                    or os.environ.get("GITHUB_REF") != "refs/heads/main" or os.environ.get("GITHUB_RUN_ATTEMPT") != "1"):
                raise ValueError("dispatch_invalid")
            ok = publisher.verify_receiver_token(token=os.environ.get("IBKR_RUNTIME_DAILY_SYNC_TOKEN", ""),
                                                 origin=publisher.console_base_url())
        except Exception:
            ok = False
        print(json.dumps({"status": "verified" if ok else "blocked", "business_writes": 0}))
        return 0 if ok else 1
    if _scheduled(os.environ):
        now = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
        if calendars.get_calendar("NYSE").schedule(start_date=now, end_date=now).empty:
            print(json.dumps({"status": "market_closed", "business_writes": 0}))
            return 0
    try:
        target_key, account_key = preflight(os.environ)
    except Exception:
        print(json.dumps({"status": "blocked", "reason": "primary_daily_preflight_failed"}))
        return 1
    return publisher.main(target_key=target_key, account_key=account_key)


if __name__ == "__main__":
    raise SystemExit(main())
