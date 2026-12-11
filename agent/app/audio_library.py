"""Pre-recorded audio library for script lines (v2).

Every line a bot can say from the script (greeting, pitch, questions, KB answers, …)
is recorded once on the GPU and stored as a WAV clip. Bots load the clips at
startup and play them instantly; the GPU only has to speak lines that are not in
the library (off-script answers).

Storage layout
--------------
* Supabase Storage, private bucket ``voice-lines``:
  ``{org_id}/{voice_id}/{line_key}.wav``
* Manifest table ``voice_lines`` (one row per clip, unique on org_id + line_key).
* Local disk cache (``AUDIO_LIBRARY_DIR``, default ``agent/.cache/voice-lines``) so a
  restarted bot does not download clips again.

``line_key`` is a hash of the voice settings + the exact spoken text, so:
* the same sentence in two campaigns is recorded once, and
* changing the voice, sample rate or Chatterbox settings automatically produces
  new keys (old clips are simply not used any more).
"""

from __future__ import annotations

import hashlib
import io
import os
import wave
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Protocol

from loguru import logger

BUCKET = "voice-lines"
ENGINE = "chatterbox-turbo"
# Bump when the synthesis pipeline changes in a way that alters the audio
# (e.g. a new telephony enhancement filter) so old clips are re-recorded.
RENDER_VERSION = "1"

_AGENT_ROOT = Path(__file__).resolve().parent.parent
_HTTP_TIMEOUT = 30.0


def audio_library_enabled() -> bool:
    return os.getenv("AUDIO_LIBRARY_ENABLED", "true").strip().lower() in ("1", "true", "yes")


def default_library_dir() -> Path:
    raw = os.getenv("AUDIO_LIBRARY_DIR", "").strip()
    return Path(raw) if raw else _AGENT_ROOT / ".cache" / "voice-lines"


# --- Voice profile + keys -------------------------------------------------------


@dataclass(frozen=True)
class VoiceProfile:
    """Everything that changes how a line sounds. Part of every line key."""

    voice_id: str
    sample_rate: int
    telephony: bool
    exaggeration: float
    cfg_weight: float
    norm_loudness: bool
    engine: str = ENGINE
    render_version: str = RENDER_VERSION
    # Phone pace / pause settings (app.voice_tuning); "" for non-telephony audio.
    tuning: str = ""

    def fingerprint(self) -> str:
        return "|".join(
            [
                self.engine,
                f"v{self.render_version}",
                self.voice_id,
                str(self.sample_rate),
                "tel" if self.telephony else "wide",
                f"{self.exaggeration:.3f}",
                f"{self.cfg_weight:.3f}",
                "norm" if self.norm_loudness else "raw",
                *([self.tuning] if self.tuning else []),
            ]
        )


def voice_id_for_reference(reference_path: Path | str | None) -> str:
    """Stable id for the cloned voice: ``AUDIO_VOICE_ID`` or a hash of the reference WAV."""
    override = os.getenv("AUDIO_VOICE_ID", "").strip()
    if override:
        return _safe_segment(override)
    if reference_path:
        path = Path(reference_path)
        if path.exists():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
            return f"ref-{digest}"
        return _safe_segment(f"ref-{path.stem}")
    return "default"


def voice_profile_from_settings(
    *,
    sample_rate: int,
    telephony: bool,
    reference_path: Path | str | None,
) -> VoiceProfile:
    """Build the profile exactly the way ``synthesize_pcm_sync`` picks its settings."""
    from .config import settings

    if telephony:
        exaggeration = settings.telephony_chatterbox_exaggeration
        cfg_weight = settings.telephony_chatterbox_cfg_weight
    else:
        exaggeration = settings.chatterbox_exaggeration
        cfg_weight = settings.chatterbox_cfg_weight
    from .voice_tuning import tuning_fingerprint

    return VoiceProfile(
        tuning=tuning_fingerprint() if telephony else "",
        voice_id=voice_id_for_reference(reference_path),
        sample_rate=sample_rate,
        telephony=telephony,
        exaggeration=exaggeration,
        cfg_weight=cfg_weight,
        norm_loudness=settings.chatterbox_norm_loudness,
    )


def line_key(profile: VoiceProfile, text: str) -> str:
    payload = f"{profile.fingerprint()}\n{text.strip()}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:40]


def storage_path(org_id: str, profile: VoiceProfile, key: str) -> str:
    return f"{_safe_segment(org_id)}/{profile.voice_id}/{key}.wav"


def _safe_segment(value: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in value.strip())
    return cleaned.strip(".-") or "default"


# --- WAV helpers ----------------------------------------------------------------


def pcm_to_wav(pcm: bytes, sample_rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def wav_to_pcm(wav_bytes: bytes, *, expected_rate: int | None = None) -> bytes:
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        if wf.getnchannels() != 1 or wf.getsampwidth() != 2:
            raise ValueError("voice clip must be 16-bit mono WAV")
        if expected_rate is not None and wf.getframerate() != expected_rate:
            raise ValueError(
                f"voice clip is {wf.getframerate()} Hz, expected {expected_rate} Hz"
            )
        return wf.readframes(wf.getnframes())


def pcm_duration_ms(pcm: bytes, sample_rate: int) -> int:
    return int(len(pcm) / 2 / max(1, sample_rate) * 1000)


# --- Remote store ---------------------------------------------------------------


class RemoteStore(Protocol):
    def list_keys(self, org_id: str, voice_id: str) -> set[str]: ...

    def download(self, path: str) -> bytes | None: ...

    def upload(self, path: str, wav_bytes: bytes) -> None: ...

    def record(self, row: dict) -> None: ...


class SupabaseVoiceStore:
    """Supabase Storage + ``voice_lines`` manifest over REST (service role)."""

    def __init__(self, base_url: str, service_key: str) -> None:
        import httpx

        self._base = base_url.rstrip("/")
        self._key = service_key
        self._client = httpx.Client(timeout=_HTTP_TIMEOUT)

    @classmethod
    def from_settings(cls) -> "SupabaseVoiceStore | None":
        try:
            from .supabase_client import supabase_config

            base, key = supabase_config()
        except Exception:
            return None
        return cls(base, key)

    def _headers(self, **extra: str) -> dict[str, str]:
        return {"apikey": self._key, "Authorization": f"Bearer {self._key}", **extra}

    def list_keys(self, org_id: str, voice_id: str) -> set[str]:
        keys: set[str] = set()
        page = 1000
        offset = 0
        while True:
            resp = self._client.get(
                f"{self._base}/rest/v1/voice_lines",
                params={
                    "org_id": f"eq.{org_id}",
                    "voice_id": f"eq.{voice_id}",
                    "select": "line_key",
                    "order": "line_key.asc",
                    "limit": str(page),
                    "offset": str(offset),
                },
                headers=self._headers(Accept="application/json"),
            )
            resp.raise_for_status()
            rows = resp.json()
            keys.update(str(r["line_key"]) for r in rows if r.get("line_key"))
            if len(rows) < page:
                return keys
            offset += page

    def download(self, path: str) -> bytes | None:
        resp = self._client.get(
            f"{self._base}/storage/v1/object/authenticated/{BUCKET}/{path}",
            headers=self._headers(),
        )
        if resp.status_code in (400, 404):
            return None
        resp.raise_for_status()
        return resp.content

    def upload(self, path: str, wav_bytes: bytes) -> None:
        resp = self._client.post(
            f"{self._base}/storage/v1/object/{BUCKET}/{path}",
            content=wav_bytes,
            headers=self._headers(**{"Content-Type": "audio/wav", "x-upsert": "true"}),
        )
        resp.raise_for_status()

    def record(self, row: dict) -> None:
        resp = self._client.post(
            f"{self._base}/rest/v1/voice_lines",
            params={"on_conflict": "org_id,line_key"},
            json=row,
            headers=self._headers(
                **{
                    "Content-Type": "application/json",
                    "Prefer": "resolution=merge-duplicates,return=minimal",
                }
            ),
        )
        resp.raise_for_status()


# --- Library ----------------------------------------------------------------------


@dataclass
class LoadResult:
    cache: dict[str, bytes]
    missing: list[str]
    from_disk: int = 0
    downloaded: int = 0

    @property
    def total(self) -> int:
        return len(self.cache) + len(self.missing)


class AudioLibrary:
    """Pre-recorded clips for one org + voice profile."""

    def __init__(
        self,
        *,
        org_id: str | None,
        profile: VoiceProfile,
        remote: RemoteStore | None = None,
        local_dir: Path | None = None,
        download_workers: int = 8,
    ) -> None:
        self.org_id = org_id
        self.profile = profile
        self.remote = remote if org_id else None
        self.local_dir = local_dir or default_library_dir()
        self._workers = max(1, download_workers)
        self._remote_keys: set[str] | None = None

    # paths ---------------------------------------------------------------
    def _local_path(self, key: str) -> Path:
        org = _safe_segment(self.org_id or "local")
        return self.local_dir / org / self.profile.voice_id / f"{key}.wav"

    def _remote_path(self, key: str) -> str:
        assert self.org_id
        return storage_path(self.org_id, self.profile, key)

    def _read_local(self, key: str) -> bytes | None:
        path = self._local_path(key)
        if not path.exists():
            return None
        try:
            return wav_to_pcm(path.read_bytes(), expected_rate=self.profile.sample_rate)
        except Exception as exc:  # corrupt / wrong format -> re-fetch
            logger.warning(f"Audio library: ignoring bad local clip {path.name}: {exc}")
            return None

    def _write_local(self, key: str, wav_bytes: bytes) -> None:
        path = self._local_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".wav.part")
        tmp.write_bytes(wav_bytes)
        tmp.replace(path)

    def remote_keys(self, *, refresh: bool = False) -> set[str]:
        if self.remote is None or not self.org_id:
            return set()
        if self._remote_keys is None or refresh:
            try:
                self._remote_keys = self.remote.list_keys(self.org_id, self.profile.voice_id)
            except Exception as exc:
                logger.warning(f"Audio library: could not list remote clips: {exc}")
                self._remote_keys = set()
        return self._remote_keys

    # public API ----------------------------------------------------------
    def load(self, lines: Iterable[str]) -> LoadResult:
        """Return clips for ``lines`` (text -> PCM) and the lines still missing."""
        unique: list[str] = []
        seen: set[str] = set()
        for raw in lines:
            text = (raw or "").strip()
            if text and text not in seen:
                seen.add(text)
                unique.append(text)

        result = LoadResult(cache={}, missing=[])
        to_download: list[tuple[str, str]] = []
        remote = self.remote_keys()
        for text in unique:
            key = line_key(self.profile, text)
            pcm = self._read_local(key)
            if pcm is not None:
                result.cache[text] = pcm
                result.from_disk += 1
            elif key in remote:
                to_download.append((text, key))
            else:
                result.missing.append(text)

        if to_download:
            def _fetch(item: tuple[str, str]) -> tuple[str, str, bytes | None]:
                text, key = item
                try:
                    return text, key, self.remote.download(self._remote_path(key))  # type: ignore[union-attr]
                except Exception as exc:
                    logger.warning(f"Audio library: download failed for {text[:40]!r}: {exc}")
                    return text, key, None

            with ThreadPoolExecutor(max_workers=self._workers) as pool:
                for text, key, wav_bytes in pool.map(_fetch, to_download):
                    if not wav_bytes:
                        result.missing.append(text)
                        continue
                    try:
                        pcm = wav_to_pcm(wav_bytes, expected_rate=self.profile.sample_rate)
                    except Exception as exc:
                        logger.warning(f"Audio library: bad clip for {text[:40]!r}: {exc}")
                        result.missing.append(text)
                        continue
                    self._write_local(key, wav_bytes)
                    result.cache[text] = pcm
                    result.downloaded += 1

        logger.info(
            f"Audio library ({self.profile.voice_id}): {len(result.cache)}/{result.total} lines ready "
            f"(disk={result.from_disk}, downloaded={result.downloaded}, missing={len(result.missing)})"
        )
        return result

    def save(self, text: str, pcm: bytes) -> bool:
        """Store one recorded line locally and (if configured) in Supabase. Returns True if uploaded."""
        text = text.strip()
        if not text or not pcm:
            return False
        key = line_key(self.profile, text)
        wav_bytes = pcm_to_wav(pcm, self.profile.sample_rate)
        self._write_local(key, wav_bytes)
        if self.remote is None or not self.org_id:
            return False
        path = self._remote_path(key)
        self.remote.upload(path, wav_bytes)
        self.remote.record(
            {
                "org_id": self.org_id,
                "voice_id": self.profile.voice_id,
                "line_key": key,
                "text": text,
                "sample_rate": self.profile.sample_rate,
                "storage_path": path,
                "bytes": len(wav_bytes),
                "duration_ms": pcm_duration_ms(pcm, self.profile.sample_rate),
            }
        )
        if self._remote_keys is not None:
            self._remote_keys.add(key)
        return True

    def fill_missing(
        self,
        missing: Iterable[str],
        synthesize: Callable[[str], bytes],
        *,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> tuple[dict[str, bytes], list[str]]:
        """Record ``missing`` lines with ``synthesize`` and save them. Returns (new clips, failures)."""
        todo = [t for t in missing if t and t.strip()]
        recorded: dict[str, bytes] = {}
        failed: list[str] = []
        for idx, text in enumerate(todo, start=1):
            try:
                pcm = synthesize(text)
                if not pcm:
                    raise RuntimeError("empty audio")
                recorded[text] = pcm
                try:
                    self.save(text, pcm)
                except Exception as exc:  # keep the clip in memory even if upload fails
                    logger.warning(f"Audio library: upload failed for {text[:40]!r}: {exc}")
            except Exception as exc:
                logger.warning(f"Audio library: could not record {text[:40]!r}: {exc}")
                failed.append(text)
            if on_progress:
                on_progress(idx, len(todo))
        return recorded, failed


def library_for(
    *,
    org_id: str | None,
    sample_rate: int,
    telephony: bool,
    reference_path: Path | str | None,
) -> AudioLibrary | None:
    """Library with Supabase remote when configured; ``None`` when disabled."""
    if not audio_library_enabled():
        return None
    profile = voice_profile_from_settings(
        sample_rate=sample_rate, telephony=telephony, reference_path=reference_path
    )
    remote = SupabaseVoiceStore.from_settings() if org_id else None
    return AudioLibrary(org_id=org_id, profile=profile, remote=remote)
