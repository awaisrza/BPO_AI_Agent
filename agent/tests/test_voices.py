"""Per-campaign voice selection (dashboard → campaign → Voice)."""

from __future__ import annotations

import hashlib
import io
import wave
from pathlib import Path

import pytest

from app import voices


def _wav_bytes() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 1600)
    return buf.getvalue()


@pytest.fixture
def cache(tmp_path: Path, monkeypatch):
    d = tmp_path / "voices"
    monkeypatch.setenv("VOICE_CACHE_DIR", str(d))
    default = tmp_path / "default.wav"
    default.write_bytes(_wav_bytes())
    monkeypatch.setattr(voices, "default_reference", lambda: default)
    voices._rows.clear()
    return d, default


def test_no_voice_uses_default(cache):
    _, default = cache
    assert voices.reference_for_voice(None) == default


def test_voice_downloads_once_and_is_allowed(cache, monkeypatch):
    d, default = cache
    data = _wav_bytes()
    sha = hashlib.sha256(data).hexdigest()
    monkeypatch.setattr(
        voices,
        "_fetch_row",
        lambda vid: {"id": vid, "name": "v5", "storage_path": "org/v5.wav", "sha256": sha},
    )
    calls = []

    def fake_download(path, dest, expected_sha):
        calls.append(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)

    monkeypatch.setattr(voices, "_download", fake_download)
    ref = voices.reference_for_voice("abc")
    assert ref == d / f"{sha}.wav" and ref.exists()
    assert voices.reference_for_voice("abc") == ref
    assert calls == ["org/v5.wav"]  # second call reuses the file on the volume
    assert voices.is_allowed_reference(ref)
    assert voices.is_allowed_reference(default)


def test_unknown_or_broken_voice_falls_back(cache, monkeypatch):
    _, default = cache
    monkeypatch.setattr(voices, "_fetch_row", lambda vid: None)
    assert voices.reference_for_voice("missing") == default

    def boom(vid):
        raise RuntimeError("supabase down")

    monkeypatch.setattr(voices, "_fetch_row", boom)
    assert voices.reference_for_voice("x") == default


def test_pool_rejects_paths_outside_voice_cache(cache, tmp_path):
    outside = tmp_path / "elsewhere.wav"
    outside.write_bytes(_wav_bytes())
    assert not voices.is_allowed_reference(outside)
    assert not voices.is_allowed_reference("/etc/passwd")
    assert not voices.is_allowed_reference(None)


def test_pool_cache_key_separates_voices(monkeypatch, tmp_path):
    from app import inference_pool as pool

    default = tmp_path / "default.wav"
    monkeypatch.setattr(pool._state, "reference_path", default)
    other = tmp_path / "v5.wav"
    # Default voice keeps the old key (existing warm caches stay valid).
    assert pool._cache_key(default, 8000, True, "Hi") == "Hi"
    assert pool._cache_key(other, 8000, True, "Hi") != "Hi"
    assert pool._cache_key(other, 8000, True, "Hi") != pool._cache_key(other, 16000, False, "Hi")


def test_pool_falls_back_to_default_for_disallowed_voice(monkeypatch, tmp_path):
    from app import inference_pool as pool

    default = tmp_path / "default.wav"
    monkeypatch.setattr(pool._state, "reference_path", default)
    monkeypatch.setattr(voices, "is_allowed_reference", lambda p: False)
    assert pool._reference_for("/etc/passwd") == default
    assert pool._reference_for(None) == default


def test_builder_records_in_campaign_voice(tmp_path):
    from app import voice_library_builder as builder
    from tests.test_voice_library_builder import FakeQueue, _job, _pcm

    seen: list = []
    libs: list = []

    def synth(text, reference=None):
        seen.append(reference)
        return _pcm()

    class Lib:
        def missing(self, lines):
            return list(lines)

        def fill_missing(self, lines, fn, **kw):
            for line in lines:
                fn(line)
            return {"total": len(lines), "ready": len(lines), "new": len(lines), "failed": 0}

    def factory(**kw):
        libs.append(kw.get("reference_path"))
        return None

    voice = tmp_path / "v5.wav"
    queue = FakeQueue([_job(status="building")])
    try:
        builder.build_job(
            queue.jobs["j1"],
            queue=queue,
            synthesize=synth,
            reference=tmp_path / "default.wav",
            lines_for=lambda cid: ["Hello there."],
            library_factory=factory,
            reference_for=lambda cid: voice,
        )
    except Exception:
        pass
    assert libs == [voice]  # lines stored under the campaign voice, not the default
    assert all(r == voice for r in seen)


def test_builtin_voices_ship_in_image(cache):
    _, default = cache
    for vid, path in voices.BUILTIN_VOICES.items():
        assert path.is_file(), vid
        assert voices.reference_for_voice(vid) == path
        assert voices.is_allowed_reference(path)
    assert voices.reference_for_voice("builtin:nope") == default
