from __future__ import annotations

from pathlib import Path

import pytest

from app.audio_library import (
    AudioLibrary,
    VoiceProfile,
    line_key,
    pcm_to_wav,
    storage_path,
    voice_id_for_reference,
    wav_to_pcm,
)

PROFILE = VoiceProfile(
    voice_id="ref-abc",
    sample_rate=16000,
    telephony=True,
    exaggeration=0.6,
    cfg_weight=0.32,
    norm_loudness=True,
)


class FakeRemote:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.rows: dict[tuple[str, str], dict] = {}
        self.downloads = 0

    def list_keys(self, org_id: str, voice_id: str) -> set[str]:
        return {
            key
            for (org, key), row in self.rows.items()
            if org == org_id and row["voice_id"] == voice_id
        }

    def download(self, path: str) -> bytes | None:
        self.downloads += 1
        return self.objects.get(path)

    def upload(self, path: str, wav_bytes: bytes) -> None:
        self.objects[path] = wav_bytes

    def record(self, row: dict) -> None:
        self.rows[(row["org_id"], row["line_key"])] = row


def _pcm(n: int = 320) -> bytes:
    return bytes(range(256)) * (n // 256) + b"\x01\x00" * 32


def test_line_key_is_stable_and_trims_whitespace():
    assert line_key(PROFILE, "Hello there.") == line_key(PROFILE, "  Hello there.  ")
    assert len(line_key(PROFILE, "Hello there.")) == 40


def test_line_key_changes_with_voice_settings():
    other = VoiceProfile(**{**PROFILE.__dict__, "exaggeration": 0.5})
    assert line_key(PROFILE, "Hi") != line_key(other, "Hi")
    other_voice = VoiceProfile(**{**PROFILE.__dict__, "voice_id": "ref-xyz"})
    assert line_key(PROFILE, "Hi") != line_key(other_voice, "Hi")


def test_storage_path_layout():
    key = line_key(PROFILE, "Hi")
    assert storage_path("org-1", PROFILE, key) == f"org-1/ref-abc/{key}.wav"


def test_wav_roundtrip_and_rate_check():
    pcm = _pcm()
    wav = pcm_to_wav(pcm, 16000)
    assert wav_to_pcm(wav, expected_rate=16000) == pcm
    with pytest.raises(ValueError):
        wav_to_pcm(wav, expected_rate=8000)


def test_voice_id_from_reference_file(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("AUDIO_VOICE_ID", raising=False)
    ref = tmp_path / "voice.wav"
    ref.write_bytes(b"abc")
    a = voice_id_for_reference(ref)
    assert a.startswith("ref-") and len(a) == 16
    ref.write_bytes(b"abcd")
    assert voice_id_for_reference(ref) != a
    monkeypatch.setenv("AUDIO_VOICE_ID", "sarah v2")
    assert voice_id_for_reference(ref) == "sarah-v2"


def test_fill_then_load_from_remote_on_fresh_machine(tmp_path: Path):
    remote = FakeRemote()
    gpu = AudioLibrary(org_id="org-1", profile=PROFILE, remote=remote, local_dir=tmp_path / "gpu")
    lines = ["Hi, this is Alex.", "Are you on Medicare?", "Hi, this is Alex."]

    first = gpu.load(lines)
    assert first.cache == {}
    assert first.missing == ["Hi, this is Alex.", "Are you on Medicare?"]

    calls: list[str] = []

    def synth(text: str) -> bytes:
        calls.append(text)
        return _pcm()

    recorded, failed = gpu.fill_missing(first.missing, synth)
    assert failed == [] and set(recorded) == set(first.missing)
    assert len(remote.objects) == 2 and len(remote.rows) == 2

    # A bot on another machine: nothing on disk, everything comes from Supabase.
    bot = AudioLibrary(org_id="org-1", profile=PROFILE, remote=remote, local_dir=tmp_path / "bot")
    loaded = bot.load(lines)
    assert loaded.missing == []
    assert loaded.downloaded == 2
    assert loaded.cache["Are you on Medicare?"] == _pcm()

    # Restart: served from local disk, no new downloads.
    before = remote.downloads
    again = AudioLibrary(org_id="org-1", profile=PROFILE, remote=remote, local_dir=tmp_path / "bot")
    reloaded = again.load(lines)
    assert reloaded.from_disk == 2 and remote.downloads == before


def test_other_org_cannot_see_clips(tmp_path: Path):
    remote = FakeRemote()
    a = AudioLibrary(org_id="org-a", profile=PROFILE, remote=remote, local_dir=tmp_path / "a")
    a.fill_missing(["Hello."], lambda _t: _pcm())
    b = AudioLibrary(org_id="org-b", profile=PROFILE, remote=remote, local_dir=tmp_path / "b")
    assert b.load(["Hello."]).missing == ["Hello."]


def test_failed_synthesis_is_reported_not_saved(tmp_path: Path):
    remote = FakeRemote()
    lib = AudioLibrary(org_id="org-1", profile=PROFILE, remote=remote, local_dir=tmp_path)

    def synth(text: str) -> bytes:
        if "bad" in text:
            raise RuntimeError("gpu out of memory")
        return _pcm()

    recorded, failed = lib.fill_missing(["good line", "bad line"], synth)
    assert list(recorded) == ["good line"]
    assert failed == ["bad line"]
    assert len(remote.rows) == 1


def test_local_only_without_org(tmp_path: Path):
    lib = AudioLibrary(org_id=None, profile=PROFILE, remote=FakeRemote(), local_dir=tmp_path)
    assert lib.remote is None
    lib.fill_missing(["Hi."], lambda _t: _pcm())
    assert lib.load(["Hi."]).from_disk == 1
