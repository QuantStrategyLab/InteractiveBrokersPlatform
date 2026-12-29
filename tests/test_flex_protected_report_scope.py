"""Existing protected slots, not report contents, bound the sole Flex target."""
import json

import pytest

from interactive_brokers_platform.application import ibkr_flex_source as source
from interactive_brokers_platform.application.account_facts_target_config import (
    AccountFactsTargetConfigError, account_selector, parse_additional_target_configs, single_line_text,
)
from scripts import publish_account_facts_from_report as publisher


def protected_config():
    return {f"additional-{index}": {
        "project_id": f"artificial-project-{index}",
        "report_prefix": f"gs://artificial-bucket/reports/{index}",
        "target_id": f"artificial-target-{index}",
        "service_name": f"artificial-service-{index}",
        "runtime_revision": f"artificial-revision-{index}",
        "account_scope": f"artificial-scope-{index}",
        "account_selector": [f"DU000000{index}"],
        "deployment_selector": f"artificial-deployment-{index}",
    } for index in range(1, 4)}


@pytest.fixture(autouse=True)
def no_external_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("scope verification must not invoke external services")
    monkeypatch.setattr(source.requests, "Session", forbidden)
    monkeypatch.setattr(publisher, "build_opener", forbidden)
    monkeypatch.setattr(publisher, "publish_ibkr_account_facts_history", forbidden)


def test_shared_parser_and_original_facade_have_identical_results_and_error_contract():
    raw = json.dumps(protected_config())
    assert parse_additional_target_configs(raw) == publisher._additional_target_configs(raw)
    for bad in ("{private", '{"additional-1":{},"additional-1":{}}', "[]"):
        with pytest.raises(AccountFactsTargetConfigError) as shared:
            parse_additional_target_configs(bad)
        with pytest.raises(publisher._ProjectionError) as facade:
            publisher._additional_target_configs(bad)
        assert str(shared.value) == str(facade.value) == "target_config_invalid"
        assert facade.value.reason == "target_config_invalid" and facade.value.mismatched_fields == []


@pytest.mark.parametrize("value", [None, "plain", ["A"], ("A", "B"), [" padded"], [1], []])
def test_shared_selector_and_publisher_facade_keep_original_semantics(value):
    assert account_selector(value) == publisher._selector(value)


@pytest.mark.parametrize("value", [None, "plain", " padded", "line\nbreak", "line\rbreak", 1, ""])
def test_shared_single_line_and_publisher_facade_keep_original_semantics(value):
    assert single_line_text(value) == publisher._single_line_text(value)
