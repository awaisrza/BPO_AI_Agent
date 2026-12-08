#!/usr/bin/env python3
"""Show where the pauses are in the most recent call.

  python scripts/call_timing.py                # last call in /tmp/vicidial_events.log
  python scripts/call_timing.py LOG --calls 3  # last 3 calls

For every caller turn it prints how long the bot took to start answering
(caller finished -> bot audio starts), plus silence reprompts and Gemini reads.
"""

from __future__ import annotations

import argparse
import re
from datetime import datetime
from pathlib import Path

STAMP = re.compile(r"^(\d\d:\d\d:\d\d\.\d{3}) (.*)$")
CALL_START = ("MEDIA READY", "VICIDIAL WS handler")


def _t(stamp: str) -> datetime:
    return datetime.strptime(stamp, "%H:%M:%S.%f")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("log", nargs="?", default="/tmp/vicidial_events.log")
    parser.add_argument("--calls", type=int, default=1)
    args = parser.parse_args()

    lines = []
    for raw in Path(args.log).read_text(encoding="utf-8", errors="replace").splitlines():
        m = STAMP.match(raw)
        if m:
            lines.append((_t(m.group(1)), m.group(2)))
    if not lines:
        print("No timestamped lines yet — make a call with the updated agent first.")
        return

    starts = [i for i, (_, msg) in enumerate(lines) if any(k in msg for k in CALL_START)]
    first = starts[-args.calls] if len(starts) >= args.calls else 0
    calls = lines[first:]

    print(f"{'time':>12}  {'gap':>6}  event   (gap = caller stopped talking -> bot starts)")
    stopped_at = None
    caller_at = None
    gaps: list[float] = []
    stt_gaps: list[float] = []
    for at, msg in calls:
        gap = ""
        if "caller stopped speaking" in msg:
            stopped_at = at
            continue
        if "CALLER:" in msg:
            caller_at = at
            if stopped_at:
                stt_gaps.append((at - stopped_at).total_seconds())
        elif caller_at and ("bot speak begin" in msg or "BOT (audio sent)" in msg):
            start = stopped_at or caller_at
            seconds = (at - start).total_seconds()
            gaps.append(seconds)
            gap = f"{seconds:5.2f}s"
            caller_at = None
            stopped_at = None
        if any(k in msg for k in ("CALLER:", "BOT:", "bot speak begin", "silent", "acoustic wait (",
                                  "Gemini interpret", "MEDIA READY", "transfer", "HANGUP", "idle")):
            print(f"{at.strftime('%H:%M:%S.%f')[:-3]:>12}  {gap:>6}  {msg[:110]}")
    if stt_gaps:
        print(
            f"\nSpeech-to-text (caller stopped -> words ready): avg "
            f"{sum(stt_gaps) / len(stt_gaps):.2f}s, max {max(stt_gaps):.2f}s"
        )
    if gaps:
        print(
            f"\nBot response time after caller: avg {sum(gaps) / len(gaps):.2f}s, "
            f"max {max(gaps):.2f}s over {len(gaps)} turns"
        )


if __name__ == "__main__":
    main()
