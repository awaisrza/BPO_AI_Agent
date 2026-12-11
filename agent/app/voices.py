"""Per-campaign voices (v2).

Dashboard → Voices stores reference clips in Supabase Storage (bucket
``voice-samples``) with a row in ``voice_samples``. A campaign picks one via
``campaigns.voice_id``. This module turns that id into a local WAV path the
Chatterbox model can clone, downloading it once to the volume:

    $VOICE_CACHE_DIR/<sha256>.wav      (default /workspace/.cache/voices)

Files are named by content hash, so re-uploading the same clip under another
name reuses the download, and the audio library (keyed by the clip's hash)
reuses every line already recorded in that voice.

Anything going wrong falls back to the GPU's default voice: a bad upload or a
Supabase hiccup must never silence a live call.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from pathlib import Path
from typing import Any

import httpx
from loguru import logger

BUCKET = os.getenv("VOICE_SAMPLES_BUCKET", "voice-samples")
_ROW_TTL_SEC = float(os.getenv("VOICE_ROW_TTL_SEC", "60") or "60")
_MAX_BYTES = 20 * 1024 * 1024

_AGENT_ROOT = Path(__file__).resolve().parent.parent

# Voices shipped in the GPU image. The dashboard lists the same ids
# (dashboard/src/lib/voices.ts) — keep the two in step.
BUILTIN_VOICES: dict[str, Path] = {
    "builtin:original": _AGENT_ROOT / "models" / "benu.wav",
    "builtin:benu_v5": _AGENT_ROOT / "models" / "voices" / "benu_v5.wav",
    "builtin:benu_v3": _AGENT_ROOT / "models" / "voices" / "benu_v3.wav",
    "builtin:benu_v2": _AGENT_ROOT / "models" / "voices" / "benu_v2.wav",
}

_lock = threading.Lock()
_rows: dict[str, tuple[float, dict[str, Any] | None]] = {}


def voice_cache_dir() -> Path:
    raw = os.getenv("VOICE_CACHE_DIR", "").strip()
    if raw:
        return Path(raw)
    workspace = Path("/workspace")
    if workspace.is_dir() and os.access(workspace, os.W_OK):
        return workspace / ".cache" / "voices"
    return Path(__file__).resolve().parent.parent / ".cache" / "voices"


def default_reference() -> Path:
    from .chatterbox_paths import resolve_chatterbox_reference
    from .config import settings

    return resolve_chatterbox_reference(settings.chatterbox_reference_audio or None)


def is_allowed_reference(path: str | Path | None) -> bool:
    """Only the default voice or files we downloaded may be used (pool safety check)."""
    if not path:
        return False
    try:
        p = Path(path).resolve()
        if not p.is_file():
            return False
        if p == default_reference().resolve():
            return True
        if any(p == b.resolve() for b in BUILTIN_VOICES.values()):
            return True
        return voice_cache_dir().resolve() in p.parents
    except Exception:  # noqa: BLE001
        return False


def _fetch_row(voice_id: str) -> dict[str, Any] | None:
    now = time.monotonic()
    with _lock:
        hit = _rows.get(voice_id)
        if hit and now - hit[0] < _ROW_TTL_SEC:
            return hit[1]
    from .supabase_client import supabase_config, supabase_headers

    base, key = supabase_config()
    with httpx.Client(timeout=8.0) as client:
        resp = client.get(
            f"{base}/rest/v1/voice_samples",
            params={"id": f"eq.{voice_id}", "select": "id,name,storage_path,sha256"},
            headers=supabase_headers(key),
        )
        resp.raise_for_status()
        rows = resp.json()
    row = rows[0] if rows else None
    with _lock:
        _rows[voice_id] = (now, row)
    return row


def _download(storage_path: str, dest: Path, expected_sha: str | None) -> None:
    from .supabase_client import supabase_config

    base, key = supabase_config()
    url = f"{base}/storage/v1/object/{BUCKET}/{storage_path.lstrip('/')}"
    with httpx.Client(timeout=30.0) as client:
        resp = client.get(url, headers={"apikey": key, "Authorization": f"Bearer {key}"})
        resp.raise_for_status()
        data = resp.content
    if len(data) > _MAX_BYTES or data[:4] != b"RIFF":
        raise ValueError(f"voice sample {storage_path} is not a WAV file")
    digest = hashlib.sha256(data).hexdigest()
    if expected_sha and digest != expected_sha:
        raise ValueError(f"voice sample {storage_path} checksum mismatch")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    tmp.write_bytes(data)
    tmp.replace(dest)


def reference_for_voice(voice_id: str | None) -> Path:
    """Local WAV for a campaign's voice, downloading it once. Default voice on any problem."""
    if not voice_id:
        return default_reference()
    if voice_id.startswith("builtin:"):
        path = BUILTIN_VOICES.get(voice_id)
        if path is not None and path.is_file():
            return path
        logger.warning(f"Built-in voice {voice_id} not in this image — using default voice")
        return default_reference()
    try:
        row = _fetch_row(voice_id)
        if not row or not row.get("storage_path"):
            logger.warning(f"Voice {voice_id} not found — using default voice")
            return default_reference()
        sha = (row.get("sha256") or "").strip().lower() or None
        name = f"{sha}.wav" if sha else f"{voice_id}.wav"
        dest = voice_cache_dir() / name
        if not dest.is_file():
            logger.info(f"Downloading voice '{row.get('name')}' to {dest}")
            _download(row["storage_path"], dest, sha)
        return dest
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Voice {voice_id} unavailable ({exc}) — using default voice")
        return default_reference()


def reference_for_script(script: Any) -> Path:
    return reference_for_voice(getattr(script, "voice_id", None))
