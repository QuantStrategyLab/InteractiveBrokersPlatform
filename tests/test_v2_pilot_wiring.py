"""Offline tests for the pilot wiring foundation (synthetic values only)."""

import ast
import copy
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest

from interactive_brokers_platform.application import v2_pilot_wiring as wiring_module
from interactive_brokers_platform.application.v2_pilot_order_keys import order_readers
from interactive_brokers_platform.application.v2_pilot_run_lease import PilotJournalStore
from interactive_brokers_platform.application.v2_pilot_wiring import BrokerSession, PilotWiring, connect_broker
from interactive_brokers_platform.application.v2_pilot_wiring_config import (
    ENV_NAMES, PREFIX, PilotDeployment, PilotWiringError, load_deployment,
)
from quant_platform_kit.common.execution_state import submission_binding_digest
from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError
from tests.test_v2_pilot_config import ACCOUNT, BINDING, CAP, LIMITS, NOW
from tests.test_v2_pilot_facts import FakeIB

B = "gs://example-synthetic-test/"
LIVE_ACCOUNT = "U" + "1" * 7
DOCS = {"pilot-live-cap.v1": CAP.encode(), "pilot-execution-limits.v1": json.dumps(LIMITS).encode()}
PEER = dict(gateway_session="live-gw", account_id=LIVE_ACCOUNT, trading_switch="live-switch",
            execution_marker=B + "live/marker", capital_state=B + "live/capital", baseline_state=B + "live/baseline",
            signal_state=B + "live/signals", stop_object="live-stop")


def _lease(marker, account):
    return marker + "/account_run_lease/v1/" + submission_binding_digest({"broker": "ibkr", "account_id": account}) + ".json"


def env(**over):
    base = {
        "WINDOW_POLICY": "xnys-close-minus-30m-v1",
        "SERVICE_NAME": "pilot-paper", "STRATEGY_ID": BINDING.strategy_id, "SPEC_DIGEST": BINDING.spec_digest,
        "WRITER_NAMESPACE": "paper-writer", "WRITER_GENERATION": "gen-1",
        "LEASE_STATE": _lease(B + "paper/marker", ACCOUNT),
        "BASELINE_STATE": B + "paper/baseline", "SIGNAL_STATE": B + "paper/signals",
        "ACCOUNT_TYPE": "cash", "MAX_OBSERVATION_GAP_SECONDS": "120",
        "ACCOUNT_KEY": BINDING.account_key, "TARGET_ID": "test-target", "APPROVAL_ID": "approval-a",
        "RISK_TIER": "BALANCED_COMPOUNDING", "GATEWAY_SESSION": "paper-gw", "ACCOUNT_ID": ACCOUNT,
        "TRADING_SWITCH": "paper-switch", "EXECUTION_MARKER": B + "paper/marker",
        "CAPITAL_STATE": B + "paper/capital", "STOP_OBJECT": B + "paper/stop",
        "APPROVAL_PREFIX": B + "paper/approvals/", "CAP_SHA256": sha256(DOCS["pilot-live-cap.v1"]).hexdigest(),
        "LIMITS_SHA256": sha256(DOCS["pilot-execution-limits.v1"]).hexdigest(),
        "FUSE_URI": B + "paper/fuse", "FUSE_SPEC_DIGEST": "fuse-spec", "FUSE_PRODUCER_VERSION": "producer-1",
        "HALT_MARKER_URI": B + "paper/halt", "PEER_NAMESPACE_JSON": json.dumps(PEER),
    }
    base.update(over)
    return {PREFIX + k: v for k, v in base.items() if v is not None}


def reason(environ):
    with pytest.raises(PilotWiringError) as caught:
        load_deployment(environ)
    return caught.value.reason


def wire(environ=None, port=4002, readonly=False, accounts=(ACCOUNT,), objects=None, actual_port=None):
    """``port`` is what the adapter asked for; ``actual_port`` is what the client really holds."""
    def connector(host, requested, client_id, *, timeout, readonly):
        ib = FakeIB()
        ib.accounts = list(accounts)
        cast(Any, ib).client = SimpleNamespace(port=requested if actual_port is None else actual_port)
        return ib

    store = DOCS if objects is None else objects
    return PilotWiring(
        load_deployment(env() if environ is None else environ),
        read_object=lambda uri: store[uri.rsplit("/", 1)[1]],
        broker_session=connect_broker(connector, host="h", port=port, client_id=1, timeout=1, readonly=readonly),
    )


def test_valid_deployment_and_pinned_config():
    wiring = wire()
    assert wiring.deployment.mode == "paper"
    assert wiring.load_config(NOW).account_id == ACCOUNT
    assert wiring.deployment.writer_identity.as_dict() == dict(
        account_namespace="paper-writer", service_name="pilot-paper", generation="gen-1",
    )
    assert wiring.deployment.lease_state == _lease(B + "paper/marker", ACCOUNT)
    assert wiring.broker() is wiring.read_identity().broker


@pytest.mark.parametrize("account", ["DU0000001", "DUR000001"])
def test_both_paper_account_formats_reach_the_empty_journal(monkeypatch, account):
    monkeypatch.setattr(PilotJournalStore, "_object_store", lambda _self: SimpleNamespace(
        list=lambda _prefix: [], read_text=Mock(side_effect=AssertionError)))
    wiring = wire(env(ACCOUNT_ID=account, LEASE_STATE=_lease(B + "paper/marker", account)), accounts=(account,))
    assert wiring.load_config(NOW).account_id == account
    keys, journal = order_readers(wiring.deployment, None, lambda: NOW)
    assert keys() == {} and journal()["attempts"] == {}
    assert wiring_module._ACCOUNT_NUMBER.sub("<account-id>", f"acct {account}") == "acct <account-id>"


def test_writer_and_lease_isolation():
    for key in ("WRITER_NAMESPACE", "WRITER_GENERATION"):
        assert reason(env(**{key: "a/b"})) == "malformed"
        assert reason(env(**{key: "x" * 65})) == "malformed"
        assert reason(env(**{key: "live-switch"})) == "namespace_overlap"
    assert reason(env(LEASE_STATE=B + "paper/lease/")) == "malformed"
    assert reason(env(LEASE_STATE=B + "other/lease")) == "lease_binding_mismatch"
    assert reason(env(LEASE_STATE=_lease(B + "paper/marker", LIVE_ACCOUNT))) == "lease_binding_mismatch"
    for path in ("paper/capital.initialized", "live/capital.initialized", "live/marker", "paper/approvals/a"):
        assert reason(env(LEASE_STATE=B + path)) == "namespace_overlap"
    assert reason(env(FUSE_URI=B + "paper/capital.initialized")) == "namespace_overlap"
    assert reason(env(HALT_MARKER_URI=B + "live/capital.initialized")) == "namespace_overlap"
    assert reason({**env(), "IBKR_V2_PAPER_STATE_GCS_URI": B + "paper/capital.initialized"}) == "legacy_namespace_overlap"
    assert reason({**env(), "IBKR_V2_PAPER_STATE_GCS_URI": env()[PREFIX + "LEASE_STATE"]}) == "legacy_namespace_overlap"


@pytest.mark.parametrize("name", sorted(ENV_NAMES - {PREFIX + "PAPER_ENABLED", PREFIX + "LIVE_ENABLED", PREFIX + "REGISTRATION_SHA256"}))
def test_missing_or_blank_variable_refused(name):
    key = name.removeprefix(PREFIX)
    assert reason(env(**{key: None})) == "missing"
    assert reason(env(**{key: "  "})) == "blank"


def test_extra_variable_and_malformed_values_refused():
    assert reason({**env(), PREFIX + "SURPRISE": "x"}) == "unexpected_variable"
    assert reason(env(CAP_SHA256="abc")) == "malformed"
    assert reason(env(FUSE_URI="http://x/y")) == "malformed"
    assert reason(env(APPROVAL_PREFIX=B + "paper/approvals")) == "malformed"
    assert reason(env(PEER_NAMESPACE_JSON="{")) == "malformed"
    assert reason(env(PEER_NAMESPACE_JSON=json.dumps({**PEER, "extra": "x"}))) == "malformed"
    assert reason(env(SERVICE_NAME="other")) == "service_name_invalid"
    assert reason(env(ACCOUNT_ID=LIVE_ACCOUNT)) == "account_invalid"
    assert reason(env(SERVICE_NAME="pilot-live")) == "account_invalid"


def test_namespace_overlap_refused():
    assert reason(env(STOP_OBJECT=B + "paper/capital")) == "namespace_overlap"
    assert reason(env(HALT_MARKER_URI=B + "paper/fuse")) == "namespace_overlap"
    assert reason(env(FUSE_URI=B + "paper/approvals/fuse")) == "namespace_overlap"
    assert reason(env(STOP_OBJECT=B + "live/capital")) == "namespace_overlap"
    assert reason(env(PEER_NAMESPACE_JSON=json.dumps({**PEER, "execution_marker": B + "paper/marker/x"}))) == "namespace_overlap"


@pytest.mark.parametrize("name,value", [
    ("IBKR_V2_PAPER_STATE_GCS_URI", B + "paper/capital"),
    ("IBKR_V2_PAPER_CLAIM_GCS_PREFIX", B + "paper/marker/claims"),
    ("IBKR_V2_PAPER_HALT_MARKER_GCS_URI", B + "paper/halt"),
])
def test_legacy_route_overlap_refused(name, value):
    assert reason({**env(), name: value}) == "legacy_namespace_overlap"
    assert load_deployment({**env(), name: B + "legacy/elsewhere"})


@pytest.mark.parametrize("flag", ["IBKR_V2_PAPER_AUTONOMOUS_ENABLED", "IBKR_V2_PAPER_EXECUTE_ENABLED"])
def test_legacy_paper_route_active_refused(flag):
    assert reason({**env(), flag: "true"}) == "legacy_paper_route_active"
    assert reason({**env(), flag: "yes"}) == "legacy_paper_route_active"
    assert load_deployment({**env(), flag: "false"})


def test_strict_gcs_uris_and_alias_conflicts():
    assert reason(env(EXECUTION_MARKER=B + "/paper/marker")) == "malformed"
    assert reason(env(EXECUTION_MARKER="gs://example-synthetic-test//paper/marker")) == "malformed"
    assert reason(env(CAPITAL_STATE="paper-capital")) == "malformed"
    assert reason(env(CAPITAL_STATE=B + "paper/capital/")) == "malformed"
    assert reason(env(HALT_MARKER_URI="gs://example-synthetic-test//paper/halt")) == "malformed"
    assert reason(env(FUSE_URI=B + "paper/../fuse")) == "malformed"
    assert reason(env(STOP_OBJECT="a//b")) == "malformed"
    for key in ("execution_marker", "capital_state"):
        assert reason(env(PEER_NAMESPACE_JSON=json.dumps({**PEER, key: "gs://example-synthetic-test//live/x"}))) == "malformed"
        assert reason(env(PEER_NAMESPACE_JSON=json.dumps({**PEER, key: "not-a-uri"}))) == "malformed"
    # A legacy value with a doubled slash is the same object as the pilot's.
    assert reason({**env(), "IBKR_V2_PAPER_STATE_GCS_URI": "gs://example-synthetic-test//paper//capital"}) == "legacy_namespace_overlap"


def test_deployment_cannot_be_built_or_copied():
    good = load_deployment(env())
    with pytest.raises(PilotWiringError):
        PilotDeployment(*(getattr(good, f) for f in good.__dataclass_fields__))
    with pytest.raises(PilotWiringError):
        PilotWiring(cast(Any, {"mode": "paper"}))
    other = sha256(b"other").hexdigest()
    for change in (
        dict(halt_marker_uri=good.fuse_uri),
        dict(document_digests=(("other.v1", other),)),
        dict(document_digests=(("pilot-live-cap.v1", other), ("pilot-execution-limits.v1", other))),
        dict(namespace=replace(good.namespace, account_id=LIVE_ACCOUNT)),
        dict(mode="live"),
    ):
        with pytest.raises(PilotWiringError):
            replace(good, **change)
    wiring = wire()
    assert wiring.deployment.document_digests == good.document_digests


def test_read_document_whitelist_is_independent_of_digest_map():
    wiring = wire(objects={**DOCS, "other.v1": b"x"})
    object.__setattr__(wiring.deployment, "document_digests", (("other.v1", sha256(b"x").hexdigest()),))
    with pytest.raises(PilotWiringError) as caught:
        wiring.read_document("other.v1")
    assert caught.value.reason == "document_not_allowed"


def test_document_digest_pinned_and_not_cached():
    objects = dict(DOCS)
    wiring = wire(objects=objects)
    assert json.loads(wiring.read_document("pilot-live-cap.v1"))
    objects["pilot-live-cap.v1"] = CAP.replace("1000", "9999").encode()
    with pytest.raises(PilotWiringError) as caught:
        wiring.read_document("pilot-live-cap.v1")
    assert caught.value.reason == "document_digest_mismatch"
    with pytest.raises(PilotLimitError):
        wiring.load_config(NOW)
    for name in ("other.v1", None):
        with pytest.raises(PilotWiringError) as caught:
            wiring.read_document(cast(Any, name))
        assert caught.value.reason == "document_not_allowed"
    del objects["pilot-live-cap.v1"]
    with pytest.raises(PilotWiringError) as caught:
        wiring.read_document("pilot-live-cap.v1")
    assert caught.value.reason == "document_unreadable"


def test_identity_measured_for_paper():
    identity = wire().read_identity()
    assert (identity.gateway_mode, identity.live_credentials, identity.live_write_access) == ("paper", False, False)
    assert identity.namespace == wire().deployment.namespace


def test_identity_refusals(monkeypatch):
    def refused(wiring):
        with pytest.raises(PilotWiringError) as caught:
            wiring.read_identity()
        return caught.value.reason

    assert refused(wire(port=4001)) == "identity_port_mode_mismatch"
    assert refused(wire(port=cast(Any, True), actual_port=cast(Any, True))) == "identity_port_invalid"
    # Declared paper port, but the bound client really holds a live port (and the reverse).
    assert refused(wire(port=4002, actual_port=4001)) == "identity_port_invalid"
    assert refused(wire(port=4001, actual_port=4002)) == "identity_port_invalid"
    assert refused(wire(accounts=(ACCOUNT, "DU" + "9" * 7))) == "identity_account_mismatch"
    assert refused(wire(accounts=("DU" + "9" * 7,))) == "identity_account_mismatch"
    assert refused(wire(accounts=())) == "identity_account_mismatch"
    wiring = wire()
    monkeypatch.setenv("RUNTIME_CONTROL_CONFIG_READ_TOKEN", "<synthetic>")
    assert refused(wiring) == "live_credential_mounted"
    object.__setattr__(wiring, "broker_session", None)
    assert refused(wiring) == "broker_not_bound"
    with pytest.raises(PilotWiringError, match="broker_not_bound"):
        wiring.broker()


def live_env():
    peer = {**PEER, "account_id": ACCOUNT, "gateway_session": "paper-gw", "trading_switch": "paper-switch",
            "execution_marker": B + "paper/marker", "capital_state": B + "paper/capital",
            "baseline_state": B + "paper/baseline", "signal_state": B + "paper/signals", "stop_object": B + "paper/stop"}
    return env(SERVICE_NAME="pilot-live", GATEWAY_SESSION="live-gw", ACCOUNT_ID=LIVE_ACCOUNT, TRADING_SWITCH="live-switch",
               BASELINE_STATE=B + "live/baseline", SIGNAL_STATE=B + "live/signals",
               WRITER_NAMESPACE="live-writer", LEASE_STATE=_lease(B + "live/marker", LIVE_ACCOUNT),
               EXECUTION_MARKER=B + "live/marker", CAPITAL_STATE=B + "live/capital", STOP_OBJECT=B + "live/stop",
               APPROVAL_PREFIX=B + "live/approvals/", FUSE_URI=B + "live/fuse", HALT_MARKER_URI=B + "live/halt",
               PEER_NAMESPACE_JSON=json.dumps(peer))


def test_identity_for_live_comes_from_connection():
    live = live_env()
    wiring = wire(live, port=4001, readonly=False, accounts=(LIVE_ACCOUNT,))
    identity = wiring.read_identity()
    assert (identity.gateway_mode, identity.live_write_access) == ("live", True)
    wiring = wire(live, port=4001, readonly=True, accounts=(LIVE_ACCOUNT,))
    assert wiring.read_identity().live_write_access is False
    with pytest.raises(PilotWiringError):
        wire(live, port=7497, accounts=(LIVE_ACCOUNT,)).read_identity()


def test_wiring_modules_never_reach_unguarded_submit_paths():
    banned = {"_PaperOrderDelegate", "_AutonomousOrders", "submit_order_intent"}
    for path in Path(wiring_module.__file__).parent.glob("v2_pilot_wiring*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = set()
            if isinstance(node, ast.ImportFrom):
                names = {alias.name for alias in node.names} | {node.module or ""}
            elif isinstance(node, ast.Import):
                names = {alias.name for alias in node.names}
            elif isinstance(node, ast.Name):
                names = {node.id}
            elif isinstance(node, ast.Attribute):
                names = {node.attr}
            assert not names & banned, path.name
            assert not any(n.endswith("ibkr.execution") for n in names), path.name


def test_forged_broker_sessions_refused():
    real = wire().broker_session
    assert real is not None
    fakes = {
        "direct": lambda: BrokerSession(object()),
        "copy": lambda: copy.copy(real),
        "deepcopy": lambda: copy.deepcopy(real),
        "replace": lambda: replace(cast(Any, real), readonly=False),
    }
    for name, forge in fakes.items():
        with pytest.raises((PilotWiringError, TypeError)):
            forge()
    duck = SimpleNamespace(ib=FakeIB(), requested_port=4002, readonly=False)
    with pytest.raises(PilotWiringError) as caught:
        PilotWiring(load_deployment(env()), broker_session=cast(Any, duck))
    assert caught.value.reason == "broker_session_forged"
    wiring = wire()
    object.__setattr__(wiring, "broker_session", duck)  # bypasses construction; read_identity must still refuse
    with pytest.raises(PilotWiringError) as caught:
        wiring.read_identity()
    assert caught.value.reason == "broker_session_forged"
    with pytest.raises(PilotWiringError, match="broker_session_forged"):
        wiring.broker()


def test_malformed_names_the_failing_variable():
    for key, value in (("EXECUTION_MARKER", "gs://example-synthetic-test//x"), ("CAPITAL_STATE", "nope"),
                       ("STOP_OBJECT", "a//b"), ("FUSE_URI", B + "x/"), ("HALT_MARKER_URI", B + "x/")):
        with pytest.raises(PilotWiringError) as caught:
            load_deployment(env(**{key: value}))
        assert (caught.value.reason, caught.value.field) == ("malformed", PREFIX + key)


def test_connection_facts_cannot_be_mutated_in_place():
    wiring = wire(readonly=True, port=4002)
    broker = wiring.broker_session
    assert broker is not None
    before = wiring.read_identity()
    other = FakeIB()
    other.accounts = [ACCOUNT]
    cast(Any, other).client = SimpleNamespace(port=4002)
    for attr in ("_readonly", "readonly", "_ib", "ib", "_requested_port", "requested_port", "port", "anything"):
        for assign in (lambda v, a=attr: setattr(broker, a, v), lambda v, a=attr: object.__setattr__(broker, a, v)):
            try:
                assign(False if "only" in attr else other)
            except (AttributeError, TypeError, PilotWiringError):
                pass
    assert wiring.read_identity() == before
    assert before.live_write_access is False
    assert not hasattr(broker, "__dict__")


def test_live_readonly_record_cannot_be_rewritten():
    """A registered LIVE read-only connection keeps its facts even via the private registry."""
    from interactive_brokers_platform.application import v2_pilot_wiring as module

    wiring = wire(live_env(), port=4001, readonly=True, accounts=(LIVE_ACCOUNT,))
    broker = wiring.broker_session
    assert broker is not None
    record = module._record(broker)
    assert record is not None and not hasattr(record, "__dict__")
    other = FakeIB()
    other.accounts = [LIVE_ACCOUNT]
    cast(Any, other).client = SimpleNamespace(port=4001)
    for field, value in (("readonly", False), ("ib", other), ("requested_port", 4002)):
        for assign in (setattr, object.__setattr__):
            with pytest.raises((AttributeError, TypeError)):
                assign(record, field, value)
    assert module._record(broker) is record
    assert wiring.read_identity().live_write_access is False
    rebuilt = PilotWiring(wiring.deployment, read_object=lambda uri: DOCS[uri.rsplit("/", 1)[1]], broker_session=broker)
    assert rebuilt.read_identity().live_write_access is False


@pytest.mark.parametrize("bucket", ["x", "ab", "example..test", "bucket-", "a" * 64])
def test_both_baseline_buckets_must_pass_the_cap_store_parser(bucket):
    uri = f"gs://{bucket}/baseline"
    assert reason(env(BASELINE_STATE=uri)) == "malformed"
    assert reason(env(PEER_NAMESPACE_JSON=json.dumps(PEER | dict(baseline_state=uri)))) == "malformed"
