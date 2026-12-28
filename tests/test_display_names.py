import json
from unittest.mock import patch

from quant_platform_kit.common.display_names import display_name


def load_resolver():
    return display_name


def test_display_mapping_and_unknown_names_do_not_rewrite_inputs():
    resolve = load_resolver()
    identity = {"platform": "ibkr", "account_key": "paper", "strategy_profile": "global_macro_etf_rotation"}
    original = dict(identity)
    assert resolve("accounts", identity["account_key"], platform=identity["platform"]) == "paper"
    assert resolve("lanes", "paper", "zh") == "模拟"
    assert resolve("strategies", "custom", fallback="Operator label") == "Operator label"
    assert resolve("strategies", identity["strategy_profile"], "en") == "Global ETF Rotation"
    assert identity == original


def test_display_overrides_and_bad_configuration_keep_alerts_renderable():
    resolve = load_resolver()
    override = {"strategies": {"custom": {"en": "ETF Rotation"}}, "accounts": {"ibkr": {"sample": "custom live"}}}
    with patch.dict("os.environ", {"QSL_DISPLAY_NAMES_JSON": json.dumps(override)}):
        assert resolve("strategies", "custom", "en") == "ETF Rotation"
        assert resolve("accounts", "sample", platform="ibkr") == "custom live"
        assert resolve("accounts", "sample", platform="other") == "sample"
    for raw in ("{", "[]", "null", '{"strategy_aliases":{"custom":[]},"strategies":[]}'):
        with patch.dict("os.environ", {"QSL_DISPLAY_NAMES_JSON": raw}):
            assert resolve("strategies", "custom", fallback="Urgent") == "Urgent"
