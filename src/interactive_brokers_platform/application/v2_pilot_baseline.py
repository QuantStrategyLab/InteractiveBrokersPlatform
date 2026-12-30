"""One generation-bound baseline and its pending day roll."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
import re
from types import MappingProxyType
from typing import Any

from quant_platform_kit.common.jsonio import canonical_json_bytes, strict_json_loads
from quant_platform_kit.common.execution_state import submission_release_digest
from quant_platform_kit.common.pilot_reservations import PilotRiskState
from quant_platform_kit.risk.pilot_live_cap import exact_decimal

from .v2_pilot_bound_guard import _BoundGuard
from .v2_pilot_facts import PilotBaseline, _ET
from .v2_pilot_run_lease import REVIEW as REVIEW, PilotStore


def require(ok: object) -> None:
    if not ok:
        raise ValueError(REVIEW)


def _digest(value: str) -> str:
    require(bool(re.fullmatch("[a-f0-9]{64}", value)))
    return value


def _time(raw: str) -> datetime:
    stamp = datetime.fromisoformat(raw)
    require(stamp.utcoffset() is not None)
    return stamp


def amount(raw: str) -> Decimal:
    require(isinstance(raw, str) and bool(re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", raw)))
    return exact_decimal(Decimal(raw), "baseline")


def encode(b: PilotBaseline) -> dict[str, Any]:
    return dict(
        account_id=b.account_id, pilot_start=b.pilot_start.isoformat(), trade_date=b.trade_date.isoformat(),
        day_start_nav_usd=format(exact_decimal(b.day_start_nav_usd, "nav"), "f"),
        realized_offset_usd=format(exact_decimal(b.realized_offset_usd, "realized"), "f"),
        initial_unrealized_usd=format(exact_decimal(b.initial_unrealized_usd, "unrealized"), "f"),
        flex_through=b.flex_through.isoformat(), observed_at=b.observed_at.astimezone(_ET).isoformat(),
        cash_usd=format(exact_decimal(b.cash_usd, "cash"), "f"), positions=dict(b.positions),
        execution_ids=sorted(b.execution_ids), **({"ledger": b.ledger} if b.ledger is not None else {}),
        **({"last_held": {s: day.isoformat() for s, day in b.last_held.items()}} if b.last_held else {}),
    )


def decode(data: dict[str, Any]) -> PilotBaseline:
    positions, ids = data["positions"], data["execution_ids"]
    require(isinstance(positions, dict) and all(s and type(n) is int and n > 0 for s, n in positions.items()))
    require(isinstance(ids, list) and all(isinstance(i, str) and i.strip() for i in ids))
    require(isinstance(data["account_id"], str) and bool(data["account_id"].strip()))
    b = PilotBaseline(
        data["account_id"], date.fromisoformat(data["pilot_start"]), date.fromisoformat(data["trade_date"]),
        amount(data["day_start_nav_usd"]), amount(data["realized_offset_usd"]), amount(data["initial_unrealized_usd"]),
        date.fromisoformat(data["flex_through"]), _time(data["observed_at"]).astimezone(_ET),
        amount(data["cash_usd"]), MappingProxyType(positions.copy()), frozenset(ids), data.get("ledger"),
        MappingProxyType({s: date.fromisoformat(day) for s, day in data.get("last_held", {}).items()}),
    )
    require(all(s and b.pilot_start <= day <= b.flex_through for s, day in b.last_held.items()))
    require(b.pilot_start <= b.trade_date and b.flex_through < b.trade_date)
    require(b.observed_at.date() == b.trade_date or b.ledger and b.observed_at.date() == b.flex_through)
    require(b.day_start_nav_usd > 0 and encode(b) == data)
    return b


@dataclass(frozen=True, repr=False)
class Stage:
    # The active baseline in this same CAS object is the immutable old baseline.
    candidate: PilotBaseline
    old_watermark: datetime
    evidence_sha256: str


@dataclass(frozen=True, repr=False)
class BaselineState:
    baseline: PilotBaseline
    registration_sha256: str
    max_observation_gap: timedelta
    staged: Stage | None = None

    def dump(self) -> str:
        stage = self.staged
        return canonical_json_bytes(dict(
            schema="pilot-baseline-state.v1", baseline=encode(self.baseline),
            registration_sha256=self.registration_sha256,
            max_observation_gap_seconds=self.max_observation_gap // timedelta(seconds=1),
            staged=stage and dict(candidate=encode(stage.candidate), target_date=stage.candidate.trade_date.isoformat(),
                                  old_watermark=stage.old_watermark.isoformat(), evidence_sha256=stage.evidence_sha256),
        )).decode()

    @classmethod
    def parse(cls, text: str) -> BaselineState:
        raw = strict_json_loads(text)
        b = decode(raw["baseline"])
        item = raw["staged"]
        stage = None
        if item is not None:
            c = decode(item["candidate"])
            stage = Stage(c, _time(item["old_watermark"]), _digest(item["evidence_sha256"]))
            require(c.account_id == b.account_id and c.pilot_start == b.pilot_start and c.trade_date > b.trade_date)
            require(b.observed_at <= stage.old_watermark)
            require(stage.old_watermark < c.observed_at or c.observed_at.date() == c.flex_through == b.trade_date
                    and stage.old_watermark == c.observed_at)
        gap = raw["max_observation_gap_seconds"]
        require(type(gap) is int and gap > 0)
        result = cls(b, _digest(raw["registration_sha256"]), timedelta(seconds=gap), stage)
        require(result.dump() == text)
        return result


def load(uri: str) -> tuple[BaselineState | None, int]:
    text, version = PilotStore(uri).load()
    return (None if text is None else BaselineState.parse(text)), version


def save(uri: str, state: BaselineState, version: int, guard: _BoundGuard) -> int:
    store = PilotStore(uri, guard.session)
    text = state.dump()
    require(BaselineState.parse(text) == state and guard.session._run_lease is not None)
    require(store.compare_and_set(text, version) is True)
    confirmed, generation = store.load()
    require(confirmed == text)
    return generation


def matches(b: PilotBaseline, state: PilotRiskState) -> bool:
    return (state.trade_date == b.trade_date and state.day_start_nav_usd == b.day_start_nav_usd
            and state.first_day == (b.pilot_start == b.trade_date) and state.watermark >= b.observed_at)


def initialized(cap_uri: str) -> bool:
    text, _ = PilotStore(cap_uri + ".initialized").load()
    if text is None:
        return False
    require(text == '{"initialized":true}')
    return True


def writer(runtime, limits):
    return dict(identity=runtime.writer_identity.as_dict(), release=submission_release_digest(runtime.release),
                cap_record_digest=limits.cap_record.digest)


def continue_writer(runtime, saved, version, guard):
    from .v2_pilot_wiring_config import SUCCESSOR

    b = saved.baseline
    if b.ledger is None:
        return saved, version
    current = writer(runtime, guard._limits)
    if b.ledger["writer"] == current:
        return saved, version
    ns = runtime.namespace
    proof = strict_json_loads(runtime.read_document(SUCCESSOR))
    require(proof == dict(schema_version=SUCCESSOR, registration_sha256=saved.registration_sha256,
                          predecessor=b.ledger["writer"], successor=current, drained=True,
                          journal=ns.execution_marker, baseline=ns.baseline_state, capital=ns.capital_state,
                          signal=ns.signal_state, account_key=runtime.binding.account_key))
    require(saved.staged is None and current not in b.ledger["retired"])
    ledger = dict(b.ledger, writer=current, retired=[*b.ledger["retired"], b.ledger["writer"]])
    updated = replace(saved, baseline=replace(b, ledger=ledger))
    return updated, save(ns.baseline_state, updated, version, guard)
