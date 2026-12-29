"""Send the end-of-day balances of a collected Flex statement to the console."""

import json
import re
import sys
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from interactive_brokers_platform.application.ibkr_flex_account_facts import AccountFactsError, build_flex_account_facts
from scripts.console_config import console_base_url
from scripts.publish_account_facts_from_report import _NoRedirect

SYNC_URL = console_base_url() + "/api/account-facts/sync"
_ACK_LIMIT = 8192


def _refusal(error: HTTPError) -> str:
    try:
        reason = json.loads(error.read(_ACK_LIMIT)).get("error")
    except Exception:
        reason = None
    if error.code == 409 and reason == "account_facts_stale_write":
        return "newer_stored"
    if isinstance(reason, str) and re.fullmatch(r"[a-z_]{1,64}", reason):
        print(f"console refused account facts: {reason}", file=sys.stderr)
    return "sync_rejected" if 300 <= error.code < 500 else "sync_unknown"


def publish_account_facts(ledger, config) -> str:
    """One POST. A newer stored observation is kept, a lost answer is unknown and never repeated."""
    try:
        payload = build_flex_account_facts(ledger, **{key: config[key] for key in (
            "target_id", "source_binding_id", "account_scope", "expected_account_ids")})
    except AccountFactsError:
        return "source_unavailable"
    except Exception:
        return "projection_rejected"
    request = Request(SYNC_URL, data=json.dumps(payload, separators=(",", ":")).encode(), method="POST", headers={
        "Authorization": f"Bearer {config['sync_token']}", "Content-Type": "application/json",
        "User-Agent": "QSL-IBKR-AccountFacts/1.0"})
    try:
        with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=15) as response:
            ack = json.loads(response.read(_ACK_LIMIT + 1))
        if (ack.get("ok") is not True or ack.get("stored") is not True or ack.get("account_key") != config["account_key"]
                or ack.get("observation_date") != payload["observation_date"]):
            return "sync_unknown"
        return "unchanged" if ack.get("unchanged") is True else "published"
    except HTTPError as exc:
        return _refusal(exc)
    except Exception:
        return "sync_unknown"


def account_facts_result(ledgers, config) -> dict:
    """Report every collected account of a daily run. A historical run never changes current balances."""
    if config.get("report_date"):
        return {}
    targets = {"primary": config, **config["additional_returns"]}
    return {"account_facts": {slot: publish_account_facts(ledger, targets[slot]) for slot, ledger in ledgers.items()}}
