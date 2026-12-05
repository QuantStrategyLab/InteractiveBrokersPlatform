"""Offline tests for the private V2 GCS state and cycle-claim stores."""
from __future__ import annotations
import ast, json
from datetime import datetime, timezone
from pathlib import Path
import pytest
from interactive_brokers_platform.application.v2_paper_state_store import (
    GcsV2CycleClaimStore, GcsV2HwmStateStore, V2CycleClaim, V2PersistedState, V2StateStoreError,
    _is_http_status, apply_capital_flow, build_interrupt_recovery_receipt, compute_intents_digest, parse_gcs_uri)

NOW = datetime(2026, 1, 2, 15, 0, tzinfo=timezone.utc)
DATE, DIGEST = "2026-01-02", "a" * 64
STATE_URI, CLAIM_URI = "gs://example-bucket/v2/state.json", "gs://example-bucket/v2"
STATE_KEY = "v2/state.json"

class NotFound(Exception): code = 404
class PreconditionFailed(Exception): code = 412
class Bucket:
    def __init__(self): self.rows, self.gen = {}, 0
    def bucket(self, name): return self
    def blob(self, name): return Blob(self, name)
    def write(self, name, body, match):
        if match != self.rows.get(name, (None, 0))[1]: raise PreconditionFailed
        self.gen += 1; self.rows[name] = (body, self.gen); return self.gen
class Blob:
    def __init__(self, bucket, name): self.b, self.n = bucket, name
    def reload(self):
        if self.n not in self.b.rows: raise NotFound
        self.generation = self.b.rows[self.n][1]
    def download_as_bytes(self, *, if_generation_match):
        if self.n not in self.b.rows: raise NotFound
        if self.b.rows[self.n][1] != if_generation_match: raise PreconditionFailed
        return self.b.rows[self.n][0]
    def upload_from_string(self, body, *, if_generation_match):
        self.generation = self.b.write(self.n, body, if_generation_match)
class Broken:
    def bucket(self, name): return self
    def blob(self, name): raise RuntimeError("secret-bucket-detail")

class Broker:
    def __init__(self): self.submits = 0
    def submit(self): self.submits += 1
def _err(reason): return pytest.raises(V2StateStoreError, match=f"^{reason}$")
def _state(**kw):
    return V2PersistedState(**{"equity_usd": 100000.0, "governed_hwm_usd": 120000.0,
                               "cumulative_net_deposits_usd": 100000.0, **kw})
def _hwm(bucket=None):
    bucket = bucket or Bucket(); return GcsV2HwmStateStore(STATE_URI, lambda: bucket), bucket
def _claims():
    bucket = Bucket(); return GcsV2CycleClaimStore(CLAIM_URI, lambda: bucket), bucket
def _acquire(store):
    return store.acquire_claim(DATE, intent_digest=DIGEST, planned_orders_count=2, now=lambda: NOW)

def test_uri_and_status_validation():
    assert parse_gcs_uri("gs://example-bucket/v2/state.json") == ("example-bucket", "v2/state.json")
    for uri in ("gs://bucket", "gs://bucket/", "http://b/o", "gs://b/a b", "gs://b/a?x", "gs://b/../o"):
        with _err("v2_state_config_invalid"): parse_gcs_uri(uri)
    assert _is_http_status(NotFound(), 404) and not _is_http_status(RuntimeError("404"), 404)
    assert not _is_http_status(NotFound(), 412) and _is_http_status(PreconditionFailed(), 412)

def test_state_roundtrip_and_invariants():
    state = _state(last_signal_date=DATE, updated_at="2026-01-02T15:00:00Z")
    assert V2PersistedState.from_json_bytes(state.to_json_bytes()) == state
    assert json.loads(state.to_json_bytes())["schema_version"] == "qsl.v2_hwm_state.v1"
    for kw in ({"external_reserve_h_usd": 1.0}, {"underwater_sessions": True}, {"equity_usd": 0.0},
               {"cumulative_net_deposits_usd": -1.0}, {"last_signal_date": "2026-1-2"}, {"twr_index": float("nan")}):
        with _err("v2_state_config_invalid"): _state(**kw)
    with _err("v2_state_config_invalid"): _state(updated_at="x" * 17000).to_json_bytes()
    with _err("v2_state_corrupt"): V2PersistedState.from_json_bytes(b"{")

def test_capital_flow_accounting():
    state = _state()
    deposit = apply_capital_flow(state, external_deposit_usd=1000.0)
    assert (deposit.equity_usd, deposit.governed_hwm_usd, deposit.cumulative_net_deposits_usd) == (101000.0, 121000.0, 101000.0)
    withdrawal = apply_capital_flow(state, external_withdrawal_usd=10000.0)
    assert (withdrawal.equity_usd, withdrawal.cumulative_net_deposits_usd) == (90000.0, 90000.0)
    assert withdrawal.governed_hwm_usd == pytest.approx(state.governed_hwm_usd * 0.9)
    assert withdrawal.equity_usd / withdrawal.governed_hwm_usd == pytest.approx(state.equity_usd / state.governed_hwm_usd)
    assert apply_capital_flow(state, internal_transfers=[1000.0, -1000.0]) is state
    assert apply_capital_flow(state, external_deposit_usd=5.0, internal_transfers=[1000.0, -1000.0]).cumulative_net_deposits_usd == 100005.0
    for kw in ({"external_deposit_usd": -1.0}, {"external_withdrawal_usd": 200000.0},
               {"internal_transfers": [1000.0, -999.0]}, {"internal_transfers": [True, -1.0]}):
        with _err("v2_state_config_invalid"): apply_capital_flow(state, **kw)

def test_hwm_store_404_bootstrap_save_conflict_and_sanitized_failures():
    store, bucket = _hwm()
    with _err("v2_state_not_found"): store.load()
    with _err("v2_state_not_found"): store.load_or_bootstrap(frozen_nav_usd=50000.0)
    state, generation = store.load_or_bootstrap(frozen_nav_usd=50000.0, allow_bootstrap=True)
    assert (generation, state.cumulative_net_deposits_usd) == (0, 50000.0)
    assert store.save_optimistic(state, if_generation_match=0) == 1 and store.load() == (state, 1)
    with _err("v2_state_concurrency_conflict"): store.save_optimistic(state, if_generation_match=0)
    assert STATE_KEY in bucket.rows
    with _err("v2_state_store_unavailable") as failure:
        GcsV2HwmStateStore(STATE_URI, lambda: (_ for _ in ()).throw(RuntimeError("secret-token")))
    assert "secret-token" not in str(failure.value)
    with _err("v2_state_store_unavailable") as failure:
        GcsV2HwmStateStore(STATE_URI, lambda: Broken()).load()
    assert "secret-bucket-detail" not in str(failure.value)
    store, bucket = _hwm(); bucket.rows[STATE_KEY] = (b"{", 1)
    with _err("v2_state_corrupt"): store.load()

def test_intent_digest_is_order_insensitive():
    intents = [{"symbol": "QQQ", "side": "BUY", "quantity": 2, "order_type": "MARKET", "limit_price": None},
               {"symbol": "GLD", "side": "SELL", "quantity": 1.5, "order_type": "LIMIT", "limit_price": 245.0}]
    digest = compute_intents_digest(intents)
    assert digest == compute_intents_digest(list(reversed(intents))) and len(digest) == 64
    assert compute_intents_digest([dict(intents[0], quantity=3), intents[1]]) != digest

def test_crash_interrupt_blocks_duplicate_orders_and_builds_redacted_receipt():
    store, _ = _claims(); broker = Broker()
    first = _acquire(store)
    assert first.outcome == "acquired" and first.generation == 1
    broker.submit(); broker.submit()
    retry = _acquire(store)  # crashes before mark_completed; retry hits real 412
    assert retry.outcome == "recovery_required" and retry.generation == 1 and broker.submits == 2
    receipt = build_interrupt_recovery_receipt(claim=retry.claim, broker_open_orders=[{}, {}], broker_executions=[{}, {}],
                                               broker_positions={"QQQ": 2.0, "GLD": 1.5}, settled_cash_usd=1234.5)
    assert receipt["duplicate_submission_blocked"] is True and receipt["broker_executions_count"] == 2
    assert receipt["positions_symbols"] == ["GLD", "QQQ"] and "account" not in json.dumps(receipt).lower()

def test_completed_claim_never_allows_a_second_submission():
    store, _ = _claims(); broker = Broker()
    first = _acquire(store); broker.submit(); broker.submit()
    completed, generation = store.mark_completed(first.claim, generation=first.generation, orders_placed=2, now=lambda: NOW)
    assert completed.status == "completed" and generation == 2
    assert V2CycleClaim.from_json_bytes(first.claim.to_json_bytes()) == first.claim
    assert _acquire(store).outcome == "already_completed" and broker.submits == 2
    with _err("v2_state_concurrency_conflict"):
        store.mark_completed(first.claim, generation=1, orders_placed=2, now=lambda: NOW)

def test_module_has_no_console_digest_ai_or_network_imports():
    path = Path(__file__).resolve().parents[1] / "src/interactive_brokers_platform/application/v2_paper_state_store.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imports = [node for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))]
    roots = {node.module.split(".")[0] for node in imports if isinstance(node, ast.ImportFrom) and node.module}
    roots |= {alias.name.split(".")[0] for node in imports if isinstance(node, ast.Import) for alias in node.names}
    assert roots <= {"__future__", "collections", "dataclasses", "datetime", "hashlib", "json", "math", "re", "typing"}
    text = path.read_text(encoding="utf-8").lower()
    assert all(token not in text for token in ("console_worker", "daily_digest", "ai_sentinel", "requests", "urllib", "socket"))
    assert "from google.cloud import storage" in text and "google" not in roots

def test_codex_review_regressions():
    store, bucket = _claims()
    first = _acquire(store)
    # 1. mark_completed rejects generation=0
    with _err("v2_state_config_invalid"):
        store.mark_completed(first.claim, generation=0, orders_placed=1, now=lambda: NOW)
    # 2. load_claim rejects date mismatch between path and JSON body
    bucket.rows[f"{store._claims_prefix}/2026-12-08.json"] = (first.claim.to_json_bytes(), 1)
    with _err("v2_state_corrupt"):
        store.load_claim("2026-12-08")
    # 3. Missing cumulative_net_deposits_usd fails closed as corrupt
    with _err("v2_state_corrupt"):
        V2PersistedState.from_json_bytes(json.dumps({"schema_version": "qsl.v2_hwm_state.v1", "equity_usd": 100.0, "governed_hwm_usd": 100.0}).encode())
    # 4. Recovery receipt rejects account-prefixed position keys & accepts negative settled cash
    with _err("v2_state_config_invalid"):
        build_interrupt_recovery_receipt(claim=first.claim, broker_open_orders=[], broker_executions=[], broker_positions={"acct:QQQ": 1.0}, settled_cash_usd=10.0)
    neg = build_interrupt_recovery_receipt(claim=first.claim, broker_open_orders=[], broker_executions=[], broker_positions={"QQQ": 1.0}, settled_cash_usd=-2.0)
    assert neg["settled_cash_usd"] == -2.0
    # 5. Simultaneous deposit and withdrawal in one cycle
    s = V2PersistedState(equity_usd=1000.0, governed_hwm_usd=1200.0, cumulative_net_deposits_usd=1000.0)
    both = apply_capital_flow(s, external_deposit_usd=100.0, external_withdrawal_usd=50.0)
    assert both.equity_usd == 1050.0 and both.cumulative_net_deposits_usd == 1050.0
    # 6. URI rejects '..' in bucket name & client error clears __context__
    with _err("v2_state_config_invalid"):
        parse_gcs_uri("gs://example..bucket/state.json")
    with pytest.raises(V2StateStoreError) as exc_info:
        GcsV2HwmStateStore("gs://example-bucket/s.json", client_factory=lambda: (_ for _ in ()).throw(RuntimeError("secret-leak-raw")))
    assert exc_info.value.__context__ is None and "secret-leak-raw" not in repr(exc_info.value)
