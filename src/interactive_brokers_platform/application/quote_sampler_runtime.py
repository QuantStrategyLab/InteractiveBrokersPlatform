"""Narrow read-only IBKR connection used by the quote sampler.

This module deliberately bypasses the runtime broker adapters and their paper
execution admission.  It opens a read-only client with no trading-permission
probe and has no order, execution, settlement, or command-consumer import.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from quant_platform_kit.ibkr.connection import connect_ib as _connect_ib
from quant_platform_kit.ibkr.connection import ensure_event_loop as _ensure_event_loop


def connect_read_only_quote_client(
    *,
    host: str,
    port: int,
    client_id: int,
    timeout: int,
    connect_ib_fn: Callable[..., Any] | None = None,
    ensure_event_loop_fn: Callable[[], Any] | None = None,
) -> Any:
    """Open one read-only Gateway session for market-data reads.

    The caller supplies the already-resolved host/port/client ID.  Only the
    read-only read path is used: no account validation, no trading-permission
    probe, and no broker adapter construction.
    """

    if not isinstance(host, str) or not host.strip():
        raise RuntimeError("read-only quote sampling requires a Gateway host")
    if type(port) is not int or not 1 <= port <= 65535:
        raise RuntimeError("read-only quote sampling requires a valid Gateway port")
    if type(client_id) is not int or client_id <= 0:
        raise RuntimeError(
            "read-only quote sampling requires a configured nonzero client ID"
        )

    ensure_loop = ensure_event_loop_fn or _ensure_event_loop
    connector = connect_ib_fn or _connect_ib
    ensure_loop()
    return connector(host, port, client_id, timeout=timeout, readonly=True)


__all__ = ("connect_read_only_quote_client",)
