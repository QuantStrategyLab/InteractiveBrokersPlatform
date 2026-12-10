"""IBKR notification integration; no broker, allocation, or risk decisions."""
from __future__ import annotations

from collections.abc import Mapping
from contextvars import ContextVar
from datetime import datetime, timezone
import hashlib
import re
import json
import os

from quant_platform_kit.notifications.unified_contract import (
    CandidatePersistenceError, IncidentTracker, NotificationEvent,
    effective_notification_mode, route_notification_event, unified_notification_enabled,
)
from quant_platform_kit.notifications.ordered_store import (
    OrderedMarkerStore as _QPKOrderedMarkerStore,
    StaleObservation,
    independent_sender_receipt as _qpk_independent_sender_receipt,
)
from quant_platform_kit.common.operational_notification_localization import resolve_operational_notification_locale

FLAG = "IBKR_UNIFIED_NOTIFICATION_ENABLED"
_RUN = ContextVar("ibkr_notification_run", default=None)


def enabled(env=None):
    values = os.environ if env is None else env
    return unified_notification_enabled(values, FLAG)


def effective_mode(env=None):
    values = os.environ if env is None else env
    return effective_notification_mode(values, FLAG)


def with_run(report, function, *args, **kwargs):
    token = _RUN.set(report)
    try:
        return function(*args, **kwargs)
    finally:
        _RUN.reset(token)


_CLEAN_PAUSED_BLOCK_REASONS = frozenset({"control_plane_paused", "control_plane_snapshot_only"})


def is_explicit_control_plane_pause(decision) -> bool:
    """Delegate explicit Console-pause check to application runtime-control module."""
    from interactive_brokers_platform.application.runtime_control_client import (
        is_explicit_control_plane_pause as _is_explicit_pause,
    )

    return _is_explicit_pause(decision)


def build_control_plane_paused_summary() -> dict[str, object]:
    """Build canonical no-op execution summary for an explicit Console pause."""
    return {
        "execution_status": "no_op",
        "no_op_reason": "control_plane_paused",
        "orders_submitted_count": 0,
        "orders_pending_count": 0,
        "orders_filled_count": 0,
        "orders_partially_filled_count": 0,
        "notification_digest": {
            "schema_version": "qsl.notification_cycle.v1",
            "dry_run": True,
            "routine": False,
            "order_count": None,
            "fill_count": None,
        },
    }


def persist_paused_run(report, *, env=None) -> bool:
    """Persist canonical paused digest candidate for an explicit Console-paused run."""
    from quant_platform_kit.common.runtime_control_client import is_control_plane_paused_report

    if not enabled(env) or not is_control_plane_paused_report(report):
        return False
    summary = report.get("summary") if isinstance(report.get("summary"), Mapping) else {}
    reason_code = str(summary.get("no_op_reason") or "").strip().lower()
    if reason_code not in _CLEAN_PAUSED_BLOCK_REASONS:
        reason_code = "control_plane_paused"
    event = event_for("routine_cycle", reason=f"routine_cycle:{reason_code}", report=report)
    _, values = _identity(report.get("runtime_target"))
    if env is not None:
        values = dict(env)
    return bool(
        _checked_candidate(
            _with_routine_observations(event.to_candidate(), report),
            actually_ran=True,
            dry_run=True,
            control_paused=True,
            env=values,
        )
    )


def _paused_candidate_unconfirmed_notice(notify_lang) -> str:
    zh = resolve_operational_notification_locale(notify_lang) == "zh"
    return (
        "⚠️ 汇总候选写入未确认；请检查候选存储及运行记录。"
        if zh
        else "⚠️ Digest candidate write unconfirmed; check candidate storage and run records."
    )


def handle_control_plane_paused_run(
    report,
    *,
    log_context,
    execution_window: str,
    attach_receipt,
    finalize_report,
    log_event,
    notify_lang,
    send_message,
) -> tuple[str, int]:
    """Finalize and record an explicitly paused /run cycle without executing strategy."""
    paused_summary = build_control_plane_paused_summary()
    attach_receipt(report, paused_summary, {}, execution_failed=False)
    finalize_report(
        report,
        status="ok",
        summary=paused_summary,
        diagnostics={"result": "control_plane_paused"},
    )
    log_event(
        log_context,
        "strategy_cycle_paused",
        message="Strategy execution paused by Console control plane",
        execution_window=execution_window,
        execution_status="no_op",
        no_op_reason="control_plane_paused",
    )
    if enabled():
        try:
            if not persist_paused_run(report):
                raise RuntimeError("paused_candidate_unconfirmed")
        except Exception:
            print("notification_candidate_write_unconfirmed", flush=True)
            try:
                send_message(_paused_candidate_unconfirmed_notice(notify_lang))
            except Exception:
                print("notification_candidate_error_delivery_failed", flush=True)
    return ("Control Plane Paused", 200)


def is_clean_control_paused_block(report, execution=None, *, attention=False):
    """Return True only for clean Console-paused dry-run blocks with allowlisted reasons."""
    from quant_platform_kit.common.runtime_control_client import is_control_plane_paused_report

    if attention or not isinstance(report, Mapping) or report.get("errors"):
        return False
    if not is_control_plane_paused_report(report):
        return False
    error_summary = report.get("error_summary")
    if isinstance(error_summary, Mapping) and error_summary.get("errors"):
        return False
    summary = execution if isinstance(execution, Mapping) else report.get("summary")
    if summary is None:
        summary = {}
    if not isinstance(summary, Mapping):
        return False
    reason = str(summary.get("no_op_reason") or "").strip().lower()
    if reason not in _CLEAN_PAUSED_BLOCK_REASONS:
        return False
    return not any(
        summary.get(key)
        for key in (
            "error",
            "errors",
            "auth_expired",
            "orders_submitted_count",
            "orders_submitted",
            "orders_pending_count",
            "broker_submission_done",
            "notification_attention_reason_codes",
            "outcome_unknown",
            "submission_halted",
            "reconciliation_required",
        )
    )


def attention_run_context(*, execution=None, report=None):
    """Extract validated run timestamp and HTTPS run link from active run context."""
    from quant_platform_kit.risk.attention_notify import extract_attention_run_context

    active_report = report if isinstance(report, Mapping) else _RUN.get()
    return extract_attention_run_context(active_report, execution)


class GCSMarkerStore:
    """Generation-checked private notification state, separate from trading state."""
    def __init__(self, prefix, *, client=None):
        if not str(prefix).startswith("gs://"):
            raise ValueError("notification_marker_store_missing")
        from google.cloud import storage
        self.prefix = prefix.rstrip("/")
        self.client = client or storage.Client()
        self.blob_factory = storage.Blob.from_string

    def read(self, key):
        from google.api_core.exceptions import NotFound
        blob = self.blob_factory(f"{self.prefix}/{key}.json", client=self.client)
        try:
            body = blob.download_as_bytes(retry=None, timeout=30)
        except NotFound:
            return None, None
        if blob.generation is None:
            raise ValueError("notification_marker_generation_missing")
        return int(blob.generation), json.loads(body)

    def compare_and_set(self, key, generation, value):
        from google.api_core.exceptions import PreconditionFailed
        blob = self.blob_factory(f"{self.prefix}/{key}.json", client=self.client)
        try:
            blob.upload_from_string(json.dumps(value, allow_nan=False), content_type="application/json",
                                    if_generation_match=generation or 0, retry=None, timeout=30)
        except PreconditionFailed:
            return False
        return True


class GCSCandidateStore(GCSMarkerStore):
    def publish(self, key, revision, payload):
        """Publish schema-compatible JSON; generations prevent stale overwrites."""
        from google.api_core.exceptions import NotFound, PreconditionFailed
        identity_keys = ("platform_id", "opaque_account_uid", "target_id", "strategy_profile", "business_day")
        identity = [payload["runs"][0].get(k) for k in identity_keys]
        scope = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        for _ in range(8):
            blob = self.blob_factory(f"{self.prefix}/{key}.json", client=self.client)
            try:
                blob.reload(retry=None, timeout=30)
                generation = int(blob.generation)
                metadata = blob.metadata or {}
                if metadata.get("notification_scope") != scope:
                    old = json.loads(blob.download_as_bytes(retry=None, timeout=30))
                    if not old.get("runs") or any([row.get(k) for k in identity_keys] != identity for row in old["runs"]):
                        raise ValueError("notification_candidate_slot_identity_conflict")
                previous = int(metadata.get("notification_revision", "0"))
                if previous >= revision:
                    return True
            except NotFound:
                generation = 0
            blob.metadata = {"notification_revision": str(revision), "notification_scope": scope}
            try:
                blob.upload_from_string(json.dumps(payload, allow_nan=False), content_type="application/json",
                                        if_generation_match=generation, retry=None, timeout=30)
            except PreconditionFailed:
                continue  # A rejected CAS is known not to have written anything.
            return True
        raise RuntimeError("notification_candidate_concurrent_update")


def _state_store(env=None):
    values = os.environ if env is None else env
    return GCSMarkerStore(values.get("IBKR_NOTIFICATION_MARKER_GCS_URI", ""))


def _snapshot_as_of_stamp(snapshot):
    if not isinstance(snapshot, Mapping) or not isinstance(snapshot.get("as_of"), str):
        return None
    try:
        stamp = datetime.fromisoformat(snapshot["as_of"].replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


def persist_candidate(fact, *, actually_ran=True, dry_run=False, control_paused=False, state_store=None, candidate_store=None, env=None,
                      block_reason=None, settlement=None, account_snapshot=None, account_snapshot_borrowed=False):
    """Persist event/run identity and bridge the existing candidate producer."""
    from interactive_brokers_platform.notifications.digest_candidate_projection import (
        merge_routine_observation_counts,
        project_notification_events,
    )
    if actually_ran is not True:
        raise CandidatePersistenceError("notification_candidate_business_run_required")
    if fact.get("coverage_status") != "known" or not fact.get("dedupe_key"):
        raise CandidatePersistenceError("notification_candidate_identity_unknown")
    if "routine_observation_counts" in fact:
        merge_routine_observation_counts(fact["routine_observation_counts"], fact["routine_observation_counts"])
    values = os.environ if env is None else env
    slot = values.get("DIGEST_STORE_TARGET", "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,40}", slot):
        raise CandidatePersistenceError("notification_candidate_slot_missing")
    state_store = state_store or _state_store(values)
    candidate_store = candidate_store or GCSCandidateStore(values.get("DIGEST_CANDIDATES_GCS_URI", ""))
    parts = [fact[k] for k in ("platform_id", "opaque_account_uid", "target_id", "strategy_profile", "business_day")]
    key = "candidate-state/" + hashlib.sha256(json.dumps(parts).encode()).hexdigest()
    record = {"event": fact, "actually_ran": actually_ran, "dry_run": dry_run}
    if control_paused:
        record["control_paused"] = True
    if settlement is not None:
        record["settlement"] = settlement
    if block_reason:
        record["block_reason"] = block_reason
    for _ in range(8):
        version, old = state_store.read(key)
        old = old or {"revision": 0, "events": {}}
        events = dict(old["events"])
        prior = events.get(fact["dedupe_key"])
        if prior is not None and settlement is not None:
            from interactive_brokers_platform.application.settlement_reporting import merge_settlement_record
            record = merge_settlement_record(prior, record)
        elif prior is not None:
            # Observation time may change across monitors; never replace facts
            # from the same run or lose an earlier abnormal observation.
            count_fields = ("order_count", "fill_count")
            def comparable(v):
                return {k: x for k, x in v["event"].items() if k not in ("occurred_at", "routine_observation_counts", *count_fields)}
            if (comparable(prior) != comparable(record)
                    or prior.get("dry_run") != dry_run
                    or bool(prior.get("control_paused")) != bool(control_paused)):
                record = {**prior, "conflict": True}
            else:
                merged = dict(prior["event"])
                conflict = prior.get("conflict") is True
                for field in count_fields:
                    before, after = merged.get(field), fact.get(field)
                    conflict |= before is not None and after is not None and before != after
                    if before is None:
                        merged[field] = after
                old_observations = prior["event"].get("routine_observation_counts")
                new_observations = fact.get("routine_observation_counts")
                if old_observations is not None and new_observations is not None:
                    merged["routine_observation_counts"] = merge_routine_observation_counts(old_observations, new_observations)
                elif new_observations is not None:
                    merged["routine_observation_counts"] = merge_routine_observation_counts(new_observations, new_observations)
                record = {**prior, "event": merged,
                          **({"conflict": True} if conflict else {}),
                          **({"block_reason": block_reason} if block_reason else {})}
        prior_has_snapshot = isinstance(prior, Mapping) and "account_snapshot" in prior
        prior_snapshot = (prior or {}).get("account_snapshot")
        prior_borrowed = bool((prior or {}).get("account_snapshot_borrowed"))
        if account_snapshot is None:
            if prior_has_snapshot:
                record["account_snapshot"] = prior_snapshot
                if prior_borrowed and prior_snapshot is not None:
                    record["account_snapshot_borrowed"] = True
                else:
                    record.pop("account_snapshot_borrowed", None)
        else:
            previous_snapshot = prior_snapshot
            empty_stock = {"holdings_scope": "stocks_only", "holdings": [], "holdings_complete": True}
            if isinstance(previous_snapshot, dict):
                for enriched, legacy in ((account_snapshot, previous_snapshot), (previous_snapshot, account_snapshot)):
                    # The old archive projection dropped this explicit empty list.
                    if (isinstance(enriched, dict) and isinstance(legacy, dict)
                            and all(enriched.get(key) == value for key, value in empty_stock.items())
                            and legacy == {key: value for key, value in enriched.items() if key not in empty_stock}):
                        previous_snapshot = account_snapshot = enriched
                        break
            if not prior_has_snapshot:
                record["account_snapshot"] = account_snapshot
                if account_snapshot_borrowed:
                    record["account_snapshot_borrowed"] = True
                else:
                    record.pop("account_snapshot_borrowed", None)
            elif previous_snapshot is None:
                # Preserve an already-recorded authoritative snapshot conflict across replays.
                record["account_snapshot"] = None
                record.pop("account_snapshot_borrowed", None)
            elif previous_snapshot == account_snapshot:
                record["account_snapshot"] = account_snapshot
                if prior_borrowed and account_snapshot_borrowed:
                    record["account_snapshot_borrowed"] = True
                else:
                    record.pop("account_snapshot_borrowed", None)
            elif prior_borrowed and not account_snapshot_borrowed:
                record["account_snapshot"] = account_snapshot
                record.pop("account_snapshot_borrowed", None)
                source_run_id = fact.get("source_run_id")
                for key_id, entry in list(events.items()):
                    if (isinstance(entry, dict) and entry.get("account_snapshot_borrowed") is True
                            and (entry.get("event") or {}).get("source_run_id") == source_run_id):
                        updated = {**entry, "account_snapshot": account_snapshot}
                        updated.pop("account_snapshot_borrowed", None)
                        events[key_id] = updated
            elif not prior_borrowed and account_snapshot_borrowed:
                record["account_snapshot"] = previous_snapshot
                record.pop("account_snapshot_borrowed", None)
            elif prior_borrowed and account_snapshot_borrowed:
                prev_stamp = _snapshot_as_of_stamp(previous_snapshot)
                curr_stamp = _snapshot_as_of_stamp(account_snapshot)
                chosen = account_snapshot if (prev_stamp is None or (curr_stamp is not None and curr_stamp >= prev_stamp)) else previous_snapshot
                record["account_snapshot"] = chosen
                record["account_snapshot_borrowed"] = True
                source_run_id = fact.get("source_run_id")
                for key_id, entry in list(events.items()):
                    if (isinstance(entry, dict) and entry.get("account_snapshot_borrowed") is True
                            and (entry.get("event") or {}).get("source_run_id") == source_run_id):
                        events[key_id] = {**entry, "account_snapshot": chosen}
            else:
                record["account_snapshot"] = None
                record.pop("account_snapshot_borrowed", None)
        events[fact["dedupe_key"]] = record
        changed = events != old["events"]
        value = {"revision": old["revision"] + int(changed), "events": events}
        if not changed or state_store.compare_and_set(key, version, value):
            payload = project_notification_events(list(events.values()))
            object_key = f"{fact['platform_id']}/{fact['business_day']}/{slot}"
            return candidate_store.publish(object_key, value["revision"], payload) is True
    raise RuntimeError("notification_candidate_concurrent_update")


def _identity(target=None):
    report = _RUN.get() or {}
    configured = json.loads(os.environ.get("RUNTIME_TARGET_JSON") or "{}")
    runtime = target or report.get("runtime_target") or configured
    values = dict(os.environ)
    bindings = json.loads(values.get("DIGEST_TARGET_BINDINGS_JSON") or "[]")
    if target is not None:
        def matches(bound):
            required = ("service_name", "strategy_profile", "account_scope")
            optional = ("account_selector", "deployment_selector", "dry_run_only")
            return isinstance(bound, Mapping) and all(bound.get(k) == runtime.get(k) and runtime.get(k) for k in required) and all(
                bound.get(k) == runtime[k] for k in optional if k in runtime)
        matched = []
        for binding in bindings:
            bound = binding.get("RUNTIME_TARGET_JSON")
            bound = json.loads(bound) if isinstance(bound, str) else bound
            if matches(bound):
                matched.append(binding)
        if len(matched) == 1:
            values.update(matched[0])
        elif matched or not matches(configured):
            for key in ("DIGEST_OPAQUE_ACCOUNT_UID", "DIGEST_TARGET_ID", "IBKR_DIGEST_OPAQUE_ACCOUNT_UID", "IBKR_DIGEST_TARGET_ID"):
                values.pop(key, None)
    return {
        "platform_id": "ibkr", "opaque_account_uid": values.get("DIGEST_OPAQUE_ACCOUNT_UID") or values.get("IBKR_DIGEST_OPAQUE_ACCOUNT_UID"),
        "target_id": values.get("DIGEST_TARGET_ID") or values.get("IBKR_DIGEST_TARGET_ID"),
        "strategy_profile": runtime.get("strategy_profile") or report.get("strategy_profile") or values.get("STRATEGY_PROFILE"),
    }, values


def event_for(kind, *, reason=None, report=None, target=None, order_count=None, fill_count=None, now=None):
    source = report if report is not None else (_RUN.get() or {})
    stamp = source.get("started_at")
    stamp = datetime.fromisoformat(stamp.replace("Z", "+00:00")) if isinstance(stamp, str) else stamp
    identity, _ = _identity(target or source.get("runtime_target"))
    return NotificationEvent(
        event_kind=kind, occurred_at=stamp or now or datetime.now(timezone.utc), **identity,
        source_run_id=source.get("run_id"), incident_reason=reason,
        order_count=order_count, fill_count=fill_count,
    )


def routine_observation_counts(report):
    """Count allowlisted routine plugin routes without exporting raw payloads."""
    summary = report.get("summary") if isinstance(report, Mapping) else None
    if not isinstance(summary, Mapping) or "routine_observation_counts" not in summary:
        return None
    routes = {"watch", "opportunity_watch", "panic_reversal", "taco_rebound"}
    counts = summary["routine_observation_counts"]
    if not isinstance(counts, Mapping) or not set(counts).issubset(routes) or any(type(value) is not int or value < 0 for value in counts.values()):
        return None
    return dict(counts)


def routine_observation_counts_from_signals(signals):
    from quant_platform_kit.notifications.digest_candidates import routine_observation_counts as count_signals
    return count_signals(signals)


def _with_routine_observations(fact, report):
    counts = routine_observation_counts(report)
    return {**fact, "routine_observation_counts": counts} if counts is not None else fact


class OrderedMarkerStore(_QPKOrderedMarkerStore):
    """Reject late observations rather than falsely establishing recovery."""

    def __init__(self, store, observed_at):
        super().__init__(store, observed_at, stale_message="notification_incident_observation_stale")


def _independent_sender_receipt(receipt, decision, event):
    """Keep opaque provider IDs; local reservation/event IDs are not receipts."""
    candidate = _qpk_independent_sender_receipt(receipt)
    if candidate is None:
        return None
    local_ids = (decision.incident_key, decision.transition_key,
                 event.to_candidate()["dedupe_key"], event.order_execution_digest)
    # Keep the stricter IBKR guard: namespaced IDs and marker object URIs must
    # not become transport receipts just because they are not exact matches.
    if any(value and value.casefold() in candidate.casefold() for value in local_ids):
        return None
    return candidate


def immediate_incident(event, send, *, recovered=False, severity=1, store=None):
    tracker = IncidentTracker(OrderedMarkerStore(store or _state_store(), event.occurred_at))
    decision = tracker.observe(event, state="recovered" if recovered else event.event_kind,
                               severity=severity, recovered=recovered)
    if decision.action in {"duplicate", "recovered"}:
        # QPK deliberately skips an unchanged value. Advance the observation
        # cursor even for duplicates so a late recovery cannot reopen a claim.
        for _ in range(8):
            version, previous = tracker.store.read(decision.incident_key)
            if previous.get("observed_at") == event.occurred_at.isoformat() or tracker.store.compare_and_set(
                    decision.incident_key, version, previous):
                return True
        raise RuntimeError("notification_marker_concurrent_update")
    if decision.action != "send":
        raise RuntimeError("notification_incident_identity_unknown")
    try:
        outcome = send()
        acknowledged = outcome is True or isinstance(outcome, Mapping) and outcome.get("acknowledged") is True
    except Exception:
        tracker.record_delivery(decision)
        raise
    # A legacy boolean ACK is not a unique transport receipt. Keep it uncertain
    # rather than inventing a message ID; either state prohibits blind resend.
    receipt = outcome.get("receipt_id") if acknowledged and isinstance(outcome, Mapping) else None
    tracker.record_delivery(decision, receipt_id=_independent_sender_receipt(receipt, decision, event))
    return acknowledged


def _incident_index(event, family, store, *, add=None):
    scope = [event.platform_id, event.target_id, event.opaque_account_uid, event.strategy_profile, family]
    if not all(isinstance(v, str) and v.strip() for v in scope):
        raise ValueError("notification_incident_identity_unknown")
    key = "incident-index/" + hashlib.sha256(json.dumps(scope).encode()).hexdigest()
    for _ in range(8):
        version, value = store.read(key)
        value = value or {"reasons": []}
        if add is None:
            return value["reasons"]
        reasons = sorted(set(value["reasons"]) | {add})
        if reasons == value["reasons"] or store.compare_and_set(key, version, {"reasons": reasons}):
            return reasons
    raise RuntimeError("notification_incident_index_concurrent_update")


def recover_incidents(event, *, family, store=None):
    from dataclasses import replace
    store = store or _state_store()
    for reason in _incident_index(event, family, store):
        immediate_incident(replace(event, incident_reason=reason), lambda: False, recovered=True, store=store)


def send_incident(event, send, *, family, severity=1, store=None):
    store = store or _state_store()
    _incident_index(event, family, store, add=event.incident_reason)
    return immediate_incident(event, send, severity=severity, store=store)


def _notification_evidence(execution):
    """Normalize informational flags only in the notification evidence."""
    flags = execution.get("risk_flags")
    if not isinstance(flags, (list, tuple)):
        return execution
    flags = tuple(flags)
    approved = execution.get("risk_gate") == "APPROVE"
    if approved and flags == ("risk_gate:passed",):
        return {**execution, "risk_flags": []}
    if (execution.get("strategy_profile") == "global_etf_rotation"
            and execution.get("execution_status") in {"no_action", "no_op"}
            and execution.get("snapshot_guard_decision") == "proceed"
            and execution.get("actionable") is False
            and execution.get("no_op_reason") in (None, "", "no_signal", "proceed")
            and (flags == ("no_execute",) or (approved and flags == ("no_execute", "risk_gate:passed")))):
        from interactive_brokers_platform.notifications.telegram import build_translator
        from us_equity_strategies.account_sizing import append_account_size_warning

        # The pinned ETF strategy emits this exact signal for its successful
        # daily check. A bare no_execute flag is also used by protection paths.
        for locale in ("zh", "en"):
            translate = build_translator(locale)
            expected = append_account_size_warning(translate("daily_check"), execution, translator=translate)
            if execution.get("signal_description") == expected:
                return {**execution, "risk_flags": [], "no_op_reason": "no_signal"}
    return execution


def _known_pending_orders(execution):
    """Recognize broker-identified, nonterminal orders without asserting a fill."""
    if execution.get("outcome_unknown") or execution.get("submission_halted") or execution.get("reconciliation_required"):
        return False
    normal_skips = {"min_notional", "quantity_zero", "target_diff_below_threshold",
                    "rebalance_diff_below_threshold", "below_threshold", "threshold_not_met"}
    if any(str(reason).partition(":")[0] not in normal_skips
           for reason in execution.get("skipped_reasons", ()) or ()):
        return False
    keys = ("orders_filled", "orders_pending", "orders_partially_filled", "option_orders_filled", "option_orders_pending", "option_orders_partially_filled")
    orders, pending = [], []
    for key in keys:
        values = execution.get(key)
        if not isinstance(values, (list, tuple)):
            return False
        count_key = key + "_count"
        if count_key in execution and (type(execution[count_key]) is not int or execution[count_key] != len(values)):
            return False
        allowed = ({"filled"} if key.endswith("_filled") and "partially" not in key else
                   {"partiallyfilled", "partial"} if "partially" in key else
                   {"submitted", "presubmitted"})
        if any(not isinstance(order, Mapping) or str(order.get("status") or "").strip().lower() not in allowed for order in values):
            return False
        orders.extend(values)
        if "pending" in key or "partially" in key:
            pending.extend(values)
    known = {"submitted", "presubmitted", "partiallyfilled", "partial", "filled"}
    ids = [str(order.get("broker_order_id") or "") if isinstance(order, Mapping) else "" for order in orders]
    return bool(pending) and len(ids) == len(set(ids)) and all(
        isinstance(order, Mapping) and order.get("broker_order_id")
        and str(order.get("status") or "").strip().lower() in known
        for order in orders
    )


def digest_evidence(execution, *, dry_run=False):
    """Derive notification counts from disjoint IBKR broker outcome collections."""
    from quant_platform_kit.notifications.digest_candidates import cycle_evidence, summary_evidence
    execution = _notification_evidence(execution)
    if dry_run:
        return summary_evidence(execution, dry_run=True)
    keys = ("orders_filled", "orders_pending", "orders_partially_filled",
            "option_orders_filled", "option_orders_pending", "option_orders_partially_filled")
    if not all(isinstance(execution.get(key), (list, tuple)) for key in keys):
        return {"schema_version": "qsl.notification_cycle.v1", "order_count": None,
                "fill_count": None, "routine": False, "dry_run": False}
    orders = [item for key in keys for item in execution[key]]
    if not orders:
        facts = summary_evidence(execution, dry_run=False)
        if _kind(execution) == "routine_cycle":
            facts["routine"] = True
        return facts
    identities = [str(order.get("broker_order_id") or "") if isinstance(order, Mapping) else "" for order in orders]
    if not all(identities) or len(set(identities)) != len(identities):
        return {"schema_version": "qsl.notification_cycle.v1", "order_count": None,
                "fill_count": None, "routine": False, "dry_run": False}
    facts = cycle_evidence(execution, orders, known_pending=_known_pending_orders(execution))
    if facts.get("routine") is True:
        from quant_platform_kit.notifications.unified_contract import order_identity_digest
        facts["order_execution_digest"] = order_identity_digest(json.dumps(sorted(identities)))
    return facts


def _kind(execution, *, dry_run=False):
    execution = _notification_evidence(execution)
    if execution.get("auth_expired") or execution.get("auth_failure"):
        return "auth_failure"
    if any(execution.get(k) for k in ("error", "errors", "fail_reason", "plugin_error", "persistence_error",
                                     "report_persistence_error", "notification_error", "strategy_plugin_error")):
        return "real_error"
    if execution.get("outcome_unknown") or execution.get("submission_halted") or execution.get("reconciliation_required"):
        return "order_status_unknown"
    known_pending = _known_pending_orders(execution)
    if not known_pending and any(execution.get(k) for k in ("orders_pending", "option_orders_pending", "orders_partially_filled",
                                     "option_orders_partially_filled", "orders_pending_count", "option_orders_pending_count",
                                     "pending_reconciliation", "reconciliation_required")):
        return "order_status_unknown"
    status = str(execution.get("execution_status") or "").lower()
    if status in {"pending", "unknown", "pending_reconciliation", "submitted", "broker_acknowledged", "partially_filled"} and not known_pending:
        return "order_status_unknown"
    if status in {"error", "failed", "failure"}:
        return "real_error"
    if (status == "blocked" or status.endswith("_blocked")
            or any(execution.get(k) for k in ("execution_blocked_reason", "notification_attention_reason_codes",
                                              "account_new_risk_buy_blocked", "small_account_buy_blocked", "risk_flags"))
            or str(execution.get("risk_gate") or "").upper() in {"BLOCK", "BLOCKED", "REJECT", "REJECTED", "DENY", "DENIED"}):
        return "blocked_run"
    if known_pending:
        return "order_submitted"
    raw_reason = str(execution.get("no_op_reason") or "")
    reason = raw_reason.split(":", 1)[0]
    for window_reason in ("outside_execution_window", "outside_monthly_execution_window"):
        if raw_reason.startswith(window_reason + " "):
            reason = window_reason
            break
    known_reasons = {"", "no_action", "no_signal", "no_rebalance", "below_threshold", "threshold_not_met",
        "rebalance_diff_below_threshold", "target_diff_below_threshold", "min_notional", "quantity_zero",
        "outside_execution_window", "outside_monthly_execution_window", "execution_already_recorded"}
    if reason not in known_reasons or status not in {"no_action", "no_op", "completed", "executed", "dry_run", "dry_run_completed"}:
        return "real_error"
    if ":" in raw_reason:
        if reason in {"min_notional", "quantity_zero"}:
            if not re.fullmatch(r"[A-Z0-9.,_-]{1,100}", raw_reason.split(":", 1)[1]):
                return "real_error"
        elif reason not in {"outside_execution_window", "outside_monthly_execution_window",
                            "execution_already_recorded"}:
            return "real_error"
    normal_skips = {"min_notional", "quantity_zero", "target_diff_below_threshold",
                    "rebalance_diff_below_threshold", "below_threshold", "threshold_not_met"}
    if any(str(skip).partition(":")[0] not in normal_skips
           for skip in execution.get("skipped_reasons", ()) or ()):
        return "real_error"
    orders = list(execution.get("orders_submitted") or ()) + list(execution.get("option_orders_submitted") or ())
    if not dry_run and orders:
        if any(not isinstance(order, Mapping) or str(order.get("status") or "").lower() not in {"filled", "completed", "executed"} for order in orders):
            return "order_status_unknown"
        return "order_submitted"
    if not dry_run and (execution.get("orders_filled") or execution.get("option_orders_filled")):
        return "fill"
    if not dry_run and (execution.get("broker_submission_done") or execution.get("orders_submitted_count")):
        return "order_status_unknown"
    # Reuse every existing urgent-field exclusion. This copy is notification
    # evidence only; the execution result and its admission decision are intact.
    from quant_platform_kit.notifications.digest_routing import defer_routine_cycle_to_digest
    guard = {**execution, "execution_status": "no_action", "no_op_reason": "", "broker_submission_done": False}
    if dry_run:
        # Preview orders are not broker events; urgent/error evidence above
        # still takes precedence over this routing-only copy.
        for key in ("orders_submitted", "orders_pending", "orders_filled", "orders_partially_filled",
                    "option_orders_submitted", "option_orders_pending", "option_orders_filled",
                    "option_orders_partially_filled", "orders_submitted_count", "option_orders_submitted_count"):
            guard.pop(key, None)
    if not defer_routine_cycle_to_digest(guard, submitted_order_count=0, mode="daily_digest"):
        return "real_error"
    return "routine_cycle"


def _cycle_attention_notification(kind, execution, report, diagnostics=""):
    """Render incident facts with QPK; never forward a legacy heartbeat body."""
    from interactive_brokers_platform.notifications.events import RenderedNotification
    from interactive_brokers_platform.notifications.redaction import redact_notification_diagnostics
    from quant_platform_kit.notifications._redaction import redact_sensitive_text
    from quant_platform_kit.risk import attention as shared
    from interactive_brokers_platform.strategy_registry import STRATEGY_CATALOG

    locale = resolve_operational_notification_locale(
        os.environ.get("QSL_NOTIFY_LANG") or os.environ.get("NOTIFY_LANG"))
    profile = report.get("strategy_profile") or (report.get("runtime_target") or {}).get("strategy_profile")
    profile = profile if isinstance(profile, str) and profile in STRATEGY_CATALOG.definitions else "unknown"
    # Structured codes only; arbitrary provider prose stays inside diagnostics.
    reason = kind
    for key in ("execution_blocked_reason", "no_op_reason"):
        value = execution.get(key)
        if (isinstance(value, str) and value not in {"proceed", "no_signal", "no_action", "no_rebalance"}
                and re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*(?::[a-zA-Z0-9_]+)?", value) and len(value) <= 160):
            reason = redact_notification_diagnostics(value)
            break
    blocked = kind == "blocked_run"
    decision = shared.AttentionDecision(
        level=shared.AttentionLevel.ACTION,
        reason_codes=("new_risk_prohibited" if blocked else "operational_uncertain",),
        dd_ratio=None, should_notify=True, next_step_key="open_console_confirm")
    # Use the same target-bound opaque identity as the candidate producer.
    # Never substitute a service/project name or another target's environment.
    try:
        identity, _ = with_run(report, _identity, report.get("runtime_target"))
    except (ValueError, TypeError, AttributeError):
        identity = {}
    missing = [field for field in ("opaque_account_uid", "target_id")
               if not isinstance(identity.get(field), str) or identity[field].strip().lower() in {"", "unknown", "none", "account", "账户"}]
    alias = "unknown" if missing else identity["opaque_account_uid"]
    arguments = dict(locale=locale, platform="ibkr", account_alias=alias,
                     strategy_profile=profile, decision=decision, guard_reason_codes=(reason,))
    run_url = attention_run_context(execution=execution, report=report)["run_url"]
    renderer = getattr(shared, "render_attention_notification", shared.render_attention_compact)
    text = renderer(**arguments, occurred_at=report.get("started_at"), run_url=run_url)
    # Extend the pinned renderer's vocabulary locally; do not change its guards.
    from quant_platform_kit.common.operational_notification_localization import operational_notification_text
    explanations = {
        "blocked_run": ("保护规则阻断本次运行，请查看风控记录", "A protection rule blocked this run; review risk records"),
        "empty_position_decision": ("空持仓决策受到保护规则限制，请查看风控记录", "Empty-position decision blocked by protection rules; review risk records"),
        "strategy_risk_rejected": ("策略风控拒绝本次操作，请查看风控记录", "Strategy risk checks rejected this action; review risk records"),
        "rejected": ("策略风控拒绝本次操作，请查看风控记录", "Strategy risk checks rejected this action; review risk records"),
        "account_brake_source_or_submit_unavailable": ("账户保护数据或提交服务不可用，请查看风控记录", "Account protection source or submission service unavailable; review risk records"),
        "account_brake_submission_not_confirmed": ("账户保护提交未确认，请查看风控记录", "Account protection submission unconfirmed; review risk records"),
        "missing_risk_approval": ("本轮未取得明确的风控批准，请查看风控记录", "Explicit risk approval was unavailable; review risk records"),
        "non_positive_total_equity": ("账户净值非正，保护规则限制执行", "Execution restricted because account equity is not positive"),
    }
    explanation = explanations.get(reason.partition(":")[0])
    if explanation:
        text = text.replace(f"{reason}: " + operational_notification_text(locale, "attention_reason_unknown"),
                            f"{reason}: " + explanation[0 if locale == "zh" else 1])
    text = text.replace(operational_notification_text(locale, "attention_reason_unknown"),
                        "未知原因码，请查看风控记录" if locale == "zh" else "Unknown reason code; review risk records")
    if missing:
        names = {"opaque_account_uid": "DIGEST_OPAQUE_ACCOUNT_UID/IBKR_DIGEST_OPAQUE_ACCOUNT_UID", "target_id": "DIGEST_TARGET_ID/IBKR_DIGEST_TARGET_ID"}
        label = "账户未绑定（缺少或无效：" if locale == "zh" else "Account unbound (missing or invalid: "
        label += ", ".join(names[field] for field in missing) + ("）" if locale == "zh" else ")")
        text = text.replace("账户未知" if locale == "zh" else "Account unknown", label, 1)
    text = text.replace("未提供运行链接", "运行详情不可用（RUN_LINK_MISSING）").replace(
        "Run link not provided", "Run details unavailable (RUN_LINK_MISSING)")
    # Carry only the caller's decision diagnostics, never its legacy dashboard/title.
    if diagnostics:
        label = "诊断" if locale == "zh" else "Diagnostics"
        text += f"\n{label}: {redact_notification_diagnostics(diagnostics)}"
        text += ("\n快照决策不代表执行获准；本次运行仍需核对阻断或故障记录。" if locale == "zh" else
                 "\nA snapshot decision does not authorize execution; review this run's block or fault records.")
    text = redact_sensitive_text(text)
    return RenderedNotification(text, text)


def publish_cycle(publisher, *, notification, execution, attention=False, heartbeat=False, heartbeat_diagnostics=""):
    execution = _notification_evidence(execution)
    from dataclasses import replace
    from quant_platform_kit.notifications.unified_contract import order_identity_digest
    report = _RUN.get() or {}
    def mark_incident_unavailable():
        if isinstance(report, dict):
            summary = report.setdefault("summary", {})
            if isinstance(summary, dict):
                summary["notification_error"] = "notification_incident_marker_unavailable"
    from quant_platform_kit.common.runtime_control_client import is_control_plane_paused_report

    dry_run = report.get("dry_run") is True
    kind = _kind(execution, dry_run=dry_run)
    if kind in {"blocked_run", "real_error"} and is_clean_control_paused_block(report, execution, attention=attention):
        kind = "routine_cycle"
    facts = digest_evidence(execution, dry_run=dry_run)
    if kind in {"order_submitted", "fill"} and facts.get("routine") is not True:
        kind = "order_status_unknown"
    if attention and kind in {"routine_cycle", "order_submitted", "fill"}:
        kind = "receipt_unacceptable"  # Earlier attention cannot be cleared by merging a later summary.
    if heartbeat and kind not in {"routine_cycle", "order_submitted", "fill"}:
        notification = _cycle_attention_notification(kind, execution, report, heartbeat_diagnostics)
    print("notification_cycle_classified kind=" + kind, flush=True)
    reason = kind
    reason_code = str(execution.get("no_op_reason") or "").split(":", 1)[0]
    if re.fullmatch(r"[a-zA-Z0-9_]{1,100}", reason_code):
        reason += ":" + reason_code
    def coverage_notice():
        from interactive_brokers_platform.notifications.events import RenderedNotification
        zh = resolve_operational_notification_locale(os.environ.get("QSL_NOTIFY_LANG") or os.environ.get("NOTIFY_LANG")) == "zh"
        notice = "⚠️ 汇总候选写入未确认；请检查候选存储及运行记录。" if zh else "⚠️ Digest candidate write unconfirmed; check candidate storage and run records."
        return RenderedNotification(notice, notice)
    try:
        event = event_for(kind, reason=reason, order_count=facts["order_count"], fill_count=facts["fill_count"])
    except Exception:
        print("notification_cycle_identity_unavailable", flush=True)
        try:
            if kind in {"routine_cycle", "order_submitted", "fill"}:
                publisher.publish(coverage_notice())
            elif not enabled():
                publisher.publish(notification)
            else:
                mark_incident_unavailable()
        except Exception:
            print("notification_error_delivery_failed", flush=True)
        return False
    if kind in {"order_submitted", "fill"}:
        orders = [order for key in ("orders_filled", "orders_pending", "orders_partially_filled",
                                   "option_orders_filled", "option_orders_pending", "option_orders_partially_filled")
                  for order in execution.get(key, ()) or ()]
        if not orders:
            orders = list(execution.get("orders_submitted") or ()) + list(execution.get("option_orders_submitted") or ())
        ids = [next((str(order[k]) for k in ("broker_order_id", "permId", "orderId", "order_id", "execution_id") if order.get(k) is not None), "") for order in orders]
        if ids and all(ids):
            event = replace(event, order_execution_digest=order_identity_digest(json.dumps(sorted(ids))))
    sent_attempted = False
    def tracked_send():
        nonlocal sent_attempted
        sent_attempted = True
        return publisher.publish(notification)
    def immediate():
        return send_incident(event, tracked_send, family="cycle")
    control_paused = is_control_plane_paused_report(report) and kind == "routine_cycle"
    try:
        result = route_notification_event(
            event, env=os.environ, flag_key=FLAG,
            persist_candidate=lambda fact: _checked_candidate(
                _with_routine_observations(fact, report),
                actually_ran=True,
                dry_run=dry_run,
                control_paused=control_paused,
            ),
            legacy=tracked_send, immediate=immediate,
        )
    except CandidatePersistenceError:
        failure = replace(event, event_kind="real_error", incident_reason="candidate_persistence")
        coverage_attempted = False
        def send_coverage():
            nonlocal coverage_attempted
            coverage_attempted = True
            return publisher.publish(coverage_notice())
        try:
            send_incident(failure, send_coverage, family="candidate")
        except Exception:
            print("notification_candidate_and_marker_unavailable", flush=True)
            try:
                if not coverage_attempted:
                    send_coverage()
            except Exception:
                print("notification_candidate_error_delivery_failed", flush=True)
        return False
    except Exception:
        print("notification_incident_marker_unavailable_after_send" if sent_attempted else "notification_incident_marker_unavailable", flush=True)
        if enabled() and kind not in {"routine_cycle", "order_submitted", "fill"}:
            mark_incident_unavailable()
        return False
    if not result.candidate_persisted:
        print("notification_candidate_write_unconfirmed", flush=True)
    else:
        try:
            recover_incidents(event, family="candidate")
        except Exception:
            print("notification_recovery_marker_unavailable", flush=True)
    if kind == "routine_cycle":
        try:
            recover_incidents(event, family="cycle")
            recover_incidents(event, family="runtime")
        except Exception:
            print("notification_recovery_marker_unavailable", flush=True)
    return result.result is not False


def _checked_candidate(fact, **kwargs):
    try:
        return persist_candidate(fact, **kwargs)
    except Exception:
        raise CandidatePersistenceError("notification_candidate_write_unconfirmed") from None



def verified_pending_summary(report):
    summary = report.get("summary") if isinstance(report, Mapping) else None
    if not isinstance(summary, Mapping) or report.get("dry_run") is not False:
        return False
    facts = summary.get("notification_digest")
    if not isinstance(facts, Mapping):
        return False
    count = facts.get("order_count")
    if not (facts.get("schema_version") == "qsl.notification_cycle.v1" and facts.get("dry_run") is False
            and facts.get("routine") is True and type(count) is int and count > 0
            and type(summary.get("orders_submitted_count")) is int and summary.get("orders_submitted_count") == count
            and summary.get("execution_status") == "pending_reconciliation"
            and summary.get("no_op_reason") == "broker_order_pending_confirmation"):
        return False
    if not re.fullmatch(r"[0-9a-f]{64}", str(facts.get("order_execution_digest") or "")):
        return False
    return not any(scope.get(key) for scope in (report, summary, report.get("diagnostics") or {}, report.get("error_summary") or {})
                   if isinstance(scope, Mapping)
                   for key in ("errors", "error", "outcome_unknown", "submission_halted", "reconciliation_required",
                               "execution_blocked", "execution_blocked_reason", "persistence_error", "notification_error",
                               "plugin_error", "strategy_plugin_error", "strategy_plugin_alert_error",
                               "strategy_run_persistence_error", "report_persistence_error", "market_hours_check_error"))


def verified_order_summary(report):
    """Accept only a bound positive digest fact, without inferring a fill."""
    if not isinstance(report, Mapping) or report.get("dry_run") is not False:
        return False
    summary = report.get("summary")
    if not isinstance(summary, Mapping) or summary.get("execution_status") not in {"executed", "completed"}:
        return False
    facts = summary.get("notification_digest")
    if not isinstance(facts, Mapping):
        return False
    count = facts.get("order_count")
    if not (facts.get("schema_version") == "qsl.notification_cycle.v1" and facts.get("dry_run") is False
            and facts.get("routine") is True and type(count) is int and count > 0
            and type(summary.get("orders_submitted_count")) is int and summary.get("orders_submitted_count") == count
            and re.fullmatch(r"[0-9a-f]{64}", str(facts.get("order_execution_digest") or ""))):
        return False
    return not any(scope.get(key) for scope in (report, summary, report.get("diagnostics") or {}, report.get("error_summary") or {})
                   if isinstance(scope, Mapping)
                   for key in ("errors", "error", "outcome_unknown", "submission_halted", "reconciliation_required",
                               "execution_blocked", "execution_blocked_reason", "persistence_error", "notification_error",
                               "plugin_error", "strategy_plugin_error", "strategy_plugin_alert_error",
                               "strategy_run_persistence_error", "report_persistence_error", "market_hours_check_error"))


def receipt_notification_kind(report, *, quiet_eligible):
    summary = report.get("summary")
    diagnostics = report.get("diagnostics")
    if summary is not None and not isinstance(summary, Mapping) or diagnostics is not None and not isinstance(diagnostics, Mapping):
        return "receipt_unacceptable"
    summary = summary or {}
    evidence = {**report, **(diagnostics or {}), **summary}
    classification = _kind(evidence, dry_run=report.get("dry_run") is True)
    if classification in {"auth_failure", "blocked_run", "real_error"}:
        return classification
    if not isinstance(report.get("execution_receipt"), Mapping):
        status = str(summary.get("execution_status") or "").lower() if isinstance(summary, Mapping) else ""
        if (not enabled() and quiet_eligible and status in {"no_op", "no_action", "completed", "executed", "dry_run_completed", "pending", "submitted", "broker_acknowledged", "partially_filled"}
                and not any(evidence.get(key) for key in ("outcome_unknown", "submission_halted", "pending_reconciliation", "reconciliation_required"))):
            return "healthy_heartbeat"
        return "receipt_missing"
    if quiet_eligible and verified_pending_summary(report):
        return "healthy_heartbeat"
    receipt_outcome = report["execution_receipt"].get("outcome")
    if (quiet_eligible and isinstance(summary, Mapping)
            and str(summary.get("execution_status") or "").lower() in {"no_op", "no_action", "completed", "executed", "dry_run_completed", "pending", "submitted", "broker_acknowledged", "partially_filled"}
            and (classification != "order_status_unknown" or receipt_outcome in {"submitted", "broker_acknowledged", "partially_filled"})):
        return "healthy_heartbeat"
    if classification in {"auth_failure", "order_status_unknown", "blocked_run", "real_error"}:
        return classification
    return "healthy_heartbeat" if quiet_eligible else "receipt_unacceptable"

def monitor_message(kind):
    zh = resolve_operational_notification_locale(os.environ.get("QSL_NOTIFY_LANG") or os.environ.get("NOTIFY_LANG")) == "zh"
    messages = {
        "receipt_missing": ("⚠️ 缺少执行回执；请检查最近一次运行。", "⚠️ Execution receipt missing; check the latest run."),
        "receipt_stale": ("⚠️ 执行回执已过期；请检查最近应运行的周期。", "⚠️ Execution receipt stale; check the latest due cycle."),
        "receipt_unacceptable": ("⚠️ 执行回执未满足验收要求；请检查运行证据。", "⚠️ Execution receipt unacceptable; review the run evidence."),
        "auth_failure": ("⚠️ 认证失败；请检查认证状态。", "⚠️ Authentication failed; check authentication status."),
        "real_error": ("⚠️ 运行检查失败；请检查运行记录。", "⚠️ Runtime check failed; review the run records."),
        "order_status_unknown": ("⚠️ 订单状态未决或未知；请核对订单状态。", "⚠️ Order status pending or unknown; reconcile the order status."),
        "blocked_run": ("⚠️ 本次运行被保护规则阻断；请核对运行证据。", "⚠️ Run blocked by a protection rule; review the run evidence."),
        "drill_error": ("⚠️ 模拟演练未通过核验；请检查运行证据。", "⚠️ Dry-run verification failed; review the run evidence."),
    }
    return messages.get(kind, messages["receipt_unacceptable"])[0 if zh else 1]


def publish_monitor(*, kind, send, report=None, target=None, now=None, family="receipt", send_error=None):
    """Called only after the existing monitor has classified its original evidence."""
    if not enabled() and kind != "healthy_heartbeat":
        return send()
    source = report or {}
    try:
        target = target or source.get("runtime_target")
        facts = (source.get("summary") or {}).get("notification_digest") or {}
        valid_facts = facts.get("schema_version") == "qsl.notification_cycle.v1" and facts.get("dry_run") is False
        event = event_for(kind, reason=kind, report=source, target=target, now=now,
                          order_count=facts.get("order_count") if valid_facts else None,
                          fill_count=facts.get("fill_count") if valid_facts else None)
        _, values = _identity(target)
    except Exception:
        print("notification_monitor_identity_unavailable", flush=True)
        if kind == "healthy_heartbeat":
            if send_error:
                send_error()
            return False
        return False
    # A monitor observation is ordered by its check time. The candidate stays in
    # the original source run's business window; its incident uses fresh proof.
    from dataclasses import replace
    observed = replace(event, occurred_at=now or datetime.now(timezone.utc))
    def immediate():
        return send_incident(observed, send, family=family, store=_state_store(values))
    if report is None:
        # QRS has no non-counting monitor channel. No receipt means no business
        # run to attach a candidate to; keep only the durable immediate alert.
        try:
            return immediate()
        except Exception:
            print("notification_monitor_marker_unavailable", flush=True)
            return False
    from quant_platform_kit.common.runtime_control_client import is_control_plane_paused_report

    monitor_paused = is_control_plane_paused_report(source) and kind in {"routine_cycle", "healthy_heartbeat"}
    try:
        result = route_notification_event(
            event, env=os.environ, flag_key=FLAG,
            persist_candidate=lambda fact: _checked_candidate(_with_routine_observations(fact, source), actually_ran=report is not None,
                dry_run=source.get("dry_run") is True, control_paused=monitor_paused, env=values),
            legacy=send, immediate=immediate,
        )
    except CandidatePersistenceError:
        print("notification_candidate_write_unconfirmed", flush=True)
        if send_error:
            send_error()
        return False
    except Exception:
        print("notification_monitor_marker_unavailable", flush=True)
        if kind == "healthy_heartbeat":
            if send_error:
                send_error()
            return False
        return False
    if not result.candidate_persisted:
        print("notification_candidate_write_unconfirmed", flush=True)
    if kind == "healthy_heartbeat":
        try:
            recover_incidents(observed, family=family, store=_state_store(values))
        except Exception:
            print("notification_recovery_marker_unavailable", flush=True)
    return result.result is not False


def publish_runtime_failure(exc, send):
    if not enabled():
        return send()
    event = event_for("real_error", reason="runtime_setup:" + type(exc).__name__)
    try:
        return send_incident(event, send, family="runtime")
    except Exception:
        print("notification_runtime_marker_unavailable", flush=True)
        return False


def publish_risk_attention(decision, publish, *, profile, reasons=(), recovery_proven=False):
    """Observe notification severity only; never change the admission decision."""
    from dataclasses import replace
    rank = getattr(decision.level, "rank", None)
    rank = rank if isinstance(rank, int) else {"ok": 0, "watch": 1, "action": 2, "halt": 3}[decision.level.value]
    event = event_for("risk_escalation", reason="new_risk_attention:" + ",".join(sorted(str(v) for v in reasons)))
    event = replace(event, strategy_profile=profile)
    try:
        if rank < 2:
            if recovery_proven:
                recover_incidents(event, family="risk")
            return {"sent": 0, "skipped": 1, "failed": 0}
        counts = {"sent": 0, "skipped": 1, "failed": 0}
        def send():
            nonlocal counts
            counts = publish()
            return counts.get("sent", 0) > 0 and counts.get("failed", 0) == 0
        try:
            _checked_candidate(event.to_candidate(), actually_ran=_RUN.get() is not None, dry_run=False)
        except CandidatePersistenceError:
            print("notification_candidate_write_unconfirmed", flush=True)
        send_incident(event, send, family="risk", severity=rank)
        return counts
    except Exception:
        print("notification_attention_marker_unavailable", flush=True)
        return {"sent": 0, "skipped": 0, "failed": 1}


def is_probe_report(report):
    if not isinstance(report, Mapping) or report.get("dry_run") is not True:
        return False
    summary = report.get("summary") if isinstance(report.get("summary"), Mapping) else {}
    diagnostics = report.get("diagnostics") if isinstance(report.get("diagnostics"), Mapping) else {}
    if "execution_status" in summary or "notification_digest" in summary:
        return False
    return (
        {"buying_power", "total_equity", "positions_count"}.issubset(summary)
        or any(isinstance(e, Mapping) and e.get("stage") == "health_probe" for e in (report.get("errors") or ()))
        or "reconciliation_scheduler_job_sha256" in diagnostics
        or "maintenance_cash_observation" in diagnostics
    )


def _archived_account_snapshot(report, selector, started, now, *, allow_live_probe=False):
    from interactive_brokers_platform.application.account_facts_projection import (
        POSITIONS_SCOPE, SNAPSHOT_SCHEMA, _ACCOUNT_ID, _ProjectionError,
        _decimal_text, _observed_timestamp, _project_positions,
    )

    facts = (report.get("summary") or {}).get("account_facts")
    if ((report["dry_run"] and not (allow_live_probe and is_probe_report(report)))
            or not isinstance(facts, Mapping) or facts.get("schema_version") != SNAPSHOT_SCHEMA
            or len(selector) != 1 or not _ACCOUNT_ID.fullmatch(selector[0]) or facts.get("account_ids") != selector):
        return None
    try:
        observed = _observed_timestamp(facts.get("observed_at"))
        finished = _observed_timestamp(report.get("finished_at"))
    except _ProjectionError:
        return None
    if not started <= observed <= finished <= now:
        return None

    snapshot = {"as_of": observed.isoformat()}
    if facts.get("currency") == "USD" and facts.get("net_assets") is not None:
        try:
            equity = float(_decimal_text(facts["net_assets"]))
        except _ProjectionError:
            pass
        else:
            snapshot.update(equity=equity, equity_currency="USD")
    positions = _project_positions(facts)
    if positions:
        snapshot.update(holdings_scope=POSITIONS_SCOPE, holdings=[
            {"symbol": row["symbol"], "quantity": float(row["quantity"]), "asset_type": "stock"}
            for row in positions
        ])
    elif positions == []:
        # The account-facts projector admits an empty list only with explicit stock coverage.
        snapshot.update(holdings_scope=POSITIONS_SCOPE, holdings=[], holdings_complete=True)
    return snapshot if len(snapshot) > 1 else None


def persist_archived_reports(reports, env, *, now=None):
    target = json.loads(env["RUNTIME_TARGET_JSON"])
    required = {"platform_id", "strategy_profile", "service_name", "account_scope", "account_selector", "deployment_selector", "dry_run_only"}
    if (not required.issubset(target) or type(target["dry_run_only"]) is not bool
            or any(not isinstance(target[k], str) or not target[k].strip() for k in required - {"account_selector", "dry_run_only"})
            or not isinstance(target["account_selector"], list) or not target["account_selector"]
            or any(not isinstance(v, str) or not v.strip() for v in target["account_selector"])):
        raise ValueError("candidate_target_invalid")
    current = now or datetime.now(timezone.utc)
    from datetime import timedelta
    probe_reports, exec_reports = [], []
    for report in reports:
        source_target = report.get("runtime_target")
        stamp = datetime.fromisoformat(str(report.get("started_at", "")).replace("Z", "+00:00"))
        if (report.get("schema_version") != "runtime_report.v1" or type(report.get("dry_run")) is not bool
                or not isinstance(source_target, Mapping) or any(source_target.get(k) != target[k] for k in required)
                or report.get("platform") not in {target["platform_id"], env.get("RUNTIME_HEARTBEAT_REPORT_PLATFORM", target["platform_id"])}
                or report.get("strategy_profile") != target["strategy_profile"] or report.get("service_name") != target["service_name"]
                or not isinstance(report.get("run_id"), str) or not report["run_id"]
                or stamp.tzinfo is None or not timedelta(0) <= current - stamp <= timedelta(hours=36)
                or report.get("status") not in {"ok", "completed", "success", "error", "aborted", "failed", "skipped"}
                or target["dry_run_only"] is True and report["dry_run"] is False):
            raise ValueError("candidate_source_invalid")
        if is_probe_report(report):
            probe_reports.append((report, stamp))
        else:
            exec_reports.append((report, stamp))

    probe_snapshot = None
    if not target["dry_run_only"]:
        for report, stamp in probe_reports:
            snap = _archived_account_snapshot(
                report, target["account_selector"], stamp, current, allow_live_probe=True,
            )
            if snap and (probe_snapshot is None or (_snapshot_as_of_stamp(snap) or stamp) > (_snapshot_as_of_stamp(probe_snapshot) or stamp)):
                probe_snapshot = snap

    for report, stamp in exec_reports:
        summary = report.get("summary") or {}
        facts = summary.get("notification_digest") or {}
        kind = ("order_submitted" if verified_pending_summary(report) or verified_order_summary(report) else
                _kind({**summary, "errors": (report.get("error_summary") or {}).get("errors") or report.get("errors")}, dry_run=report["dry_run"]))
        valid_facts = facts.get("schema_version") == "qsl.notification_cycle.v1" and facts.get("dry_run") is report["dry_run"]
        from quant_platform_kit.common.runtime_control_client import is_control_plane_paused_report

        if report["status"] in {"error", "aborted", "failed"}:
            kind = "real_error"
        elif not valid_facts:
            kind = "receipt_unacceptable"
        elif kind in {"blocked_run", "real_error"} and is_clean_control_paused_block(report):
            kind = "routine_cycle"
        reason = kind
        reason_code = str(summary.get("no_op_reason") or "").split(":", 1)[0]
        if re.fullmatch(r"[a-zA-Z0-9_]{1,100}", reason_code):
            reason += ":" + reason_code
        event = NotificationEvent(
            kind, datetime.fromisoformat(report["started_at"].replace("Z", "+00:00")), platform_id="ibkr",
            opaque_account_uid=env.get("DIGEST_OPAQUE_ACCOUNT_UID"), target_id=env.get("DIGEST_TARGET_ID"),
            strategy_profile=target["strategy_profile"], source_run_id=report["run_id"], incident_reason=reason,
            order_count=facts.get("order_count") if valid_facts and not report["dry_run"] else None,
            fill_count=facts.get("fill_count") if valid_facts and not report["dry_run"] else None,
        )
        if kind in {"order_submitted", "fill"}:
            from dataclasses import replace
            from quant_platform_kit.notifications.unified_contract import order_identity_digest
            orders = list(summary.get("orders_submitted") or ()) + list(summary.get("option_orders_submitted") or ())
            ids = [next((str(order[k]) for k in ("broker_order_id", "permId", "orderId", "order_id", "execution_id") if order.get(k) is not None), "") for order in orders]
            if ids and all(ids):
                event = replace(event, order_execution_digest=order_identity_digest(json.dumps(sorted(ids))))
            elif valid_facts:
                digest = facts.get("order_execution_digest")
                if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest):
                    event = replace(event, order_execution_digest=digest)
        from interactive_brokers_platform.notifications.digest_candidate_projection import (
            _latest_notification_block_reason,
        )
        from quant_platform_kit.common.execution_receipts import attach_execution_receipt
        def validate_receipt(source):
            return attach_execution_receipt(dict(source), source.get("execution_receipt"))["execution_receipt"]
        block_reason = _latest_notification_block_reason([report], validate_receipt)
        own_snapshot = _archived_account_snapshot(report, target["account_selector"], stamp, current)
        snapshot = own_snapshot or probe_snapshot
        borrowed = own_snapshot is None and snapshot is not None
        archived_paused = is_control_plane_paused_report(report) and kind == "routine_cycle"
        if not _checked_candidate(_with_routine_observations(event.to_candidate(), report), env=env, actually_ran=True,
                                  dry_run=report["dry_run"], control_paused=archived_paused,
                                  block_reason=block_reason, account_snapshot=snapshot,
                                  account_snapshot_borrowed=borrowed):
            raise CandidatePersistenceError("notification_candidate_write_unconfirmed")
    return {"status": "projected", "uploaded": bool(exec_reports), "runs": len(exec_reports)}

