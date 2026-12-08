"""Post-processing for phone speech: brisker pace, no dead air inside a line.

Chatterbox lines can sound slow ("lazy") on the phone: long gaps between phrases,
leading/trailing silence and a relaxed speaking rate. Two cheap fixes run on the
PCM after synthesis (so they also apply to every clip in the audio library):

* ``tighten_pauses`` – shortens silences inside a line to ``max_gap_ms`` and trims
  silence at the start/end.
* ``change_tempo`` – WSOLA time-stretch: speeds speech up without changing pitch
  (no chipmunk effect) for small factors such as 1.05–1.15.

Both are pure numpy and operate on 16-bit mono PCM.
"""

from __future__ import annotations

import os

import numpy as np


def speech_rate() -> float:
    """Phone speaking-rate multiplier (1.0 = as synthesized)."""
    try:
        value = float(os.getenv("TELEPHONY_SPEECH_RATE", "1.08") or "1.08")
    except ValueError:
        value = 1.08
    return min(1.3, max(0.8, value))


def max_pause_ms() -> int:
    """Longest silence kept inside a phone line (0 = leave pauses alone)."""
    try:
        return max(0, int(os.getenv("TELEPHONY_MAX_PAUSE_MS", "300") or "300"))
    except ValueError:
        return 300


def _to_float(pcm: bytes) -> np.ndarray:
    return np.frombuffer(pcm, dtype=np.int16).astype(np.float32)


def _to_pcm(samples: np.ndarray) -> bytes:
    return np.clip(np.round(samples), -32768, 32767).astype(np.int16).tobytes()


def tighten_pauses(
    pcm: bytes,
    sample_rate: int,
    *,
    max_gap_ms: int = 300,
    edge_ms: int = 60,
    threshold_db: float = -42.0,
) -> bytes:
    """Cap silent gaps at ``max_gap_ms`` and trim leading/trailing silence to ``edge_ms``."""
    if not pcm or max_gap_ms <= 0:
        return pcm
    x = _to_float(pcm)
    frame = max(1, sample_rate // 100)  # 10 ms
    n_frames = len(x) // frame
    if n_frames < 3:
        return pcm
    frames = x[: n_frames * frame].reshape(n_frames, frame)
    rms = np.sqrt(np.mean(frames**2, axis=1) + 1e-9)
    peak = float(np.max(rms))
    if peak <= 0:
        return pcm
    silent = 20 * np.log10(rms / peak) < threshold_db

    voiced = np.flatnonzero(~silent)
    if voiced.size == 0:
        return pcm
    edge = max(0, edge_ms // 10)
    max_gap = max(1, max_gap_ms // 10)
    start = max(0, voiced[0] - edge)
    end = min(n_frames, voiced[-1] + 1 + edge)

    keep: list[np.ndarray] = []
    i = start
    while i < end:
        if not silent[i]:
            j = i
            while j < end and not silent[j]:
                j += 1
            keep.append(frames[i:j].reshape(-1))
            i = j
            continue
        j = i
        while j < end and silent[j]:
            j += 1
        run = j - i
        if run > max_gap:
            # Keep the edges of the gap so words don't get clipped.
            half = max_gap // 2
            keep.append(frames[i : i + half].reshape(-1))
            keep.append(frames[j - (max_gap - half) : j].reshape(-1))
        else:
            keep.append(frames[i:j].reshape(-1))
        i = j
    tail = x[n_frames * frame :] if end == n_frames else np.zeros(0, dtype=np.float32)
    out = np.concatenate([*keep, tail]) if keep else x
    return _to_pcm(out)


def change_tempo(pcm: bytes, sample_rate: int, rate: float) -> bytes:
    """Speed speech up (rate > 1) or slow it down without changing pitch (WSOLA)."""
    if not pcm or abs(rate - 1.0) < 0.01:
        return pcm
    x = _to_float(pcm)
    win = max(64, int(sample_rate * 0.03))  # 30 ms
    hop_out = win // 2
    hop_in = hop_out * rate
    tol = win // 4
    if len(x) < win * 3:
        return pcm

    window = np.hanning(win).astype(np.float32)
    n_out = int(len(x) / rate) + win
    out = np.zeros(n_out + win, dtype=np.float32)
    norm = np.zeros(n_out + win, dtype=np.float32)

    pad = np.concatenate([np.zeros(tol, np.float32), x, np.zeros(win + tol, np.float32)])
    prev_tail = pad[tol : tol + win]
    pos_out = 0
    k = 0
    while True:
        center = int(round(k * hop_in)) + tol
        if center + win + tol >= len(pad):
            break
        if k == 0:
            best = center
        else:
            # Pick the offset whose segment best continues the previous one.
            seg_start = center - tol
            candidates = pad[seg_start : seg_start + win + 2 * tol]
            target = prev_tail[:win]
            corr = np.correlate(candidates, target, mode="valid")
            best = seg_start + int(np.argmax(corr[: 2 * tol + 1]))
        segment = pad[best : best + win]
        out[pos_out : pos_out + win] += segment * window
        norm[pos_out : pos_out + win] += window
        prev_tail = pad[best + hop_out : best + hop_out + win]
        pos_out += hop_out
        k += 1

    length = min(pos_out + hop_out, len(out))
    norm[norm < 1e-3] = 1.0
    return _to_pcm(out[:length] / norm[:length])


def tune_for_phone(pcm: bytes, sample_rate: int) -> bytes:
    """Apply pause tightening and tempo for telephony lines."""
    gap = max_pause_ms()
    if gap:
        pcm = tighten_pauses(pcm, sample_rate, max_gap_ms=gap)
    return change_tempo(pcm, sample_rate, speech_rate())


def tuning_fingerprint() -> str:
    """Part of the audio-library key, so changing these re-records the clips."""
    return f"rate{speech_rate():.2f}-gap{max_pause_ms()}"
