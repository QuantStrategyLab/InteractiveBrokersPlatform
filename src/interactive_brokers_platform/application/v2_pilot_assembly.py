"""Bind execution or registration to one measured session and pinned deployment."""

from collections.abc import Callable, Mapping
from datetime import datetime
import os
from typing import Never

from quant_platform_kit.common.strategy_release import StrategyReleaseIdentity, build_runtime_loaded_receipt

from .v2_pilot_quotes import QuoteEvidence
from .v2_pilot_rehearsal import PaperApproval
from .v2_pilot_runtime import PilotRuntime
from .v2_pilot_signals import PilotSignals
from .v2_pilot_wiring import PilotWiring
from .v2_pilot_wiring_config import PREFIX, _read, _SHA256
from .v2_pre_submit_guard import V2PreSubmitGuardConfig


def build_pilot_runtime(
    wiring: PilotWiring, *, now: Callable[[], datetime],
    strategy_release: StrategyReleaseIdentity | Mapping[str, object],
    environ: Mapping[str, str] | None = None,
) -> PilotRuntime:
    env = os.environ if environ is None else environ
    return _assemble(wiring, now, strategy_release, env, wiring.signals(now))


def build_registration_runtime(
    wiring: PilotWiring, *, now: Callable[[], datetime],
    strategy_release: StrategyReleaseIdentity | Mapping[str, object],
) -> PilotRuntime:
    return _assemble(wiring, now, strategy_release, os.environ, None)


def _no_execution(*args: object) -> Never:
    raise ValueError("PILOT_REGISTRATION_ONLY")


def _assemble(
    wiring: PilotWiring, now: Callable[[], datetime],
    strategy_release: StrategyReleaseIdentity | Mapping[str, object],
    env: Mapping[str, str], signals: PilotSignals | None,
) -> PilotRuntime:
    d = wiring.deployment
    paper = d.mode == "paper"
    limits = wiring.load_config(now()).limits
    source, = limits.allowed_quote_sources
    evidence = QuoteEvidence()

    def read_heartbeats():
        return wiring.gateway_heartbeat(now), evidence.heartbeat(now()), wiring.read_vps_probe()

    return PilotRuntime(
        guard=V2PreSubmitGuardConfig(
            "paper" if paper else "pilot_live", d.service_name, d.namespace.account_id,
            paper_enabled=signals is not None and paper and env.get(PREFIX + "PAPER_ENABLED") == "true",
            pilot_live_enabled=signals is not None and not paper and env.get(PREFIX + "LIVE_ENABLED") == "true",
        ),
        approval_pins=d.document_digests, connection_digest=wiring._connection().connection_digest,
        namespace=d.namespace, writer_identity=d.writer_identity, lease_state=d.lease_state,
        binding=d.binding, accounts_by_key=wiring.accounts_by_key, target_id=d.target_id,
        approval_id=d.approval_id, risk_tier=d.risk_tier, registration_sha256=d.registration_sha256,
        release=build_runtime_loaded_receipt(
            strategy_release=strategy_release, loaded_at=now(),
            runtime_image_digest=_read(env, "IMAGE_SHA256", _SHA256) if limits.books else None,
        ),
        read_document=wiring.read_document, ib=wiring.broker(), read_identity=wiring.read_identity,
        quote_source=source, quote_evidence=evidence, read_halt=wiring.read_halt, read_heartbeats=read_heartbeats,
        build_scaling_reader=signals.build_scaling_reader if signals else _no_execution,
        plan=signals.plan if signals else _no_execution, now=now,
        settle_only=signals is not None and env.get(PREFIX + "SETTLE_ONLY") == "true",
        control_env=None if paper else env, live_namespace=d.peer_namespace if paper else None,
        paper_approval=PaperApproval(d.namespace, limits, d.service_name) if paper else None,
        **wiring.status_inputs(now, env),
    )
