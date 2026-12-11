"""Append high-signal call events to /tmp/vicidial_events.log (GPU diagnostics)."""

from __future__ import annotations

import os
from pathlib import Path

from loguru import logger

_TRACE = Path("/tmp/vicidial_events.log")


def _stamp() -> str:
    import time

    now = time.time()
    return time.strftime("%H:%M:%S", time.localtime(now)) + f".{int(now % 1 * 1000):03d}"


def trace_call(msg: str) -> None:
    # Timestamped so scripts/call_timing.py can measure pauses between turns.
    line = f"{_stamp()} {msg.rstrip()}"
    try:
        with _TRACE.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        pass
    logger.info(line)
