"""Resolve the protected daily publication keys for one account-facts slot."""
import json
from pathlib import PurePosixPath
from urllib.parse import urlsplit


def resolve_daily_keys(env, expected):
    prefix = PurePosixPath(urlsplit(expected["expected_report_prefix"]).path).parts
    slot = env["IBKR_ACCOUNT_FACTS_TARGET"]
    encoded = env.get("IBKR_RUNTIME_DAILY_TARGET_KEY", "")
    if encoded.startswith("{"):
        def unique_pairs(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("daily_mapping_invalid")
                result[key] = value
            return result
        mapping = json.loads(encoded, object_pairs_hook=unique_pairs)
        if not isinstance(mapping, dict) or not mapping or set(mapping) - {"primary-live", "additional-1", "additional-2", "additional-3"}:
            raise ValueError("daily_mapping_invalid")
        if any(not isinstance(value, dict) or set(value) != {"target_key", "account_key"}
               or not all(isinstance(v, str) and v and not any(c.isspace() for c in v) for v in value.values())
               for value in mapping.values()):
            raise ValueError("daily_mapping_invalid")
        if len({value["target_key"] for value in mapping.values()}) != len(mapping) or len({value["account_key"] for value in mapping.values()}) != len(mapping):
            raise ValueError("daily_mapping_invalid")
        selected = mapping.get(slot)
        if not selected:
            raise ValueError("daily_mapping_invalid")
        target_key, account_key = selected["target_key"], selected["account_key"]
    elif slot == "primary-live":
        target_key, account_key = encoded, env.get("IBKR_RUNTIME_DAILY_ACCOUNT_KEY", "")
    else:
        raise ValueError("daily_mapping_invalid")
    target = target_key.split("|")
    if len(target) != 4 or (slot == "primary-live" and ("tqqq_growth_income" not in prefix or target[1] != "tqqq_growth_income")):
        raise ValueError("daily_target_invalid")
    return target_key, account_key
