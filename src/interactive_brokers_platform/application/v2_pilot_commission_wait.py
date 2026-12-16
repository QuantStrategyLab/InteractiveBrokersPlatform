"""Bounded in-cycle wait for the commission reports of fills, without discarding what each read observed."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

MIN_READS = 3


def read_with_commission_wait(
    read_once: Callable[[], Any], hold: Callable[[Any], Any], sleep: Callable[[float], None],
    reads: int, wait_seconds: float,
) -> Any:
    """Read; while a read still lacks commission reports, submit it as an observation-only hold and read again.

    The hold is the existing QPK observe-only path: it evaluates and latches any loss the read shows, keeps the
    observation watermark moving so the wait is not an observation gap, and settles nothing. At least three reads
    are spread over ``wait_seconds``; the last read is returned whatever it shows.
    """
    reads = max(MIN_READS, reads)
    for _ in range(reads - 1):
        snapshot = read_once()
        if not snapshot.unreported:
            return snapshot
        hold(snapshot)
        sleep(max(0.0, wait_seconds) / (reads - 1))
    return read_once()
