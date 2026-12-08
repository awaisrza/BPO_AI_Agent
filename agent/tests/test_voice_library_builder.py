from __future__ import annotations

from pathlib import Path

import pytest

from app.audio_library import AudioLibrary, VoiceProfile
from app.voice_library_builder import JobSuperseded, build_job
from tests.test_audio_library import FakeRemote, _pcm

PROFILE = VoiceProfile(
    voice_id="ref-abc",
    sample_rate=16000,
    telephony=True,
    exaggeration=0.6,
    cfg_weight=0.32,
    norm_loudness=True,
)


class FakeQueue:
    def __init__(self, jobs: list[dict]) -> None:
        self.jobs = {j["id"]: dict(j) for j in jobs}
        self.updates: list[dict] = []

    def next_candidates(self) -> list[dict]:
        return [dict(j) for j in self.jobs.values() if j["status"] == "queued"]

    def claim(self, job: dict) -> dict | None:
        cur = self.jobs[job["id"]]
        if cur["status"] != job["status"] or cur["generation"] != job["generation"]:
            return None
        cur["status"] = "building"
        return dict(cur)

    def update(self, job: dict, **fields) -> None:
        cur = self.jobs[job["id"]]
        if cur["generation"] != job["generation"]:
            raise JobSuperseded(job["campaign_id"])
        cur.update(fields)
        self.updates.append(fields)


def _job(**kw) -> dict:
    return {
        "id": "j1",
        "campaign_id": "c1",
        "org_id": "org-1",
        "status": "queued",
        "generation": 1,
        **kw,
    }


def _factory(remote: FakeRemote, tmp_path: Path):
    def make(**kwargs):
        return AudioLibrary(
            org_id=kwargs["org_id"], profile=PROFILE, remote=remote, local_dir=tmp_path
        )

    return make


def test_build_records_only_missing_lines(tmp_path: Path):
    remote = FakeRemote()
    seed = AudioLibrary(org_id="org-1", profile=PROFILE, remote=remote, local_dir=tmp_path / "seed")
    seed.fill_missing(["Hi, this is Alex."], lambda _t: _pcm())

    queue = FakeQueue([_job()])
    synthesized: list[str] = []

    def synth(text: str) -> bytes:
        synthesized.append(text)
        return _pcm()

    job = queue.claim(queue.next_candidates()[0])
    stats = build_job(
        job,
        queue=queue,
        synthesize=synth,
        reference=None,
        lines_for=lambda _c: ["Hi, this is Alex.", "Are you on Medicare?", "Great!"],
        library_factory=_factory(remote, tmp_path / "gpu"),
    )
    assert synthesized == ["Are you on Medicare?", "Great!"]
    assert stats == {"total": 3, "ready": 3, "new": 2, "failed": 0}
    final = queue.jobs["j1"]
    assert final["status"] == "ready" and final["ready_lines"] == 3 and final["voice_id"] == "ref-abc"


def test_build_marks_failed_when_lines_fail(tmp_path: Path):
    queue = FakeQueue([_job(status="building")])

    def synth(text: str) -> bytes:
        if text == "boom":
            raise RuntimeError("cuda error")
        return _pcm()

    build_job(
        queue.jobs["j1"],
        queue=queue,
        synthesize=synth,
        reference=None,
        lines_for=lambda _c: ["ok", "boom"],
        library_factory=_factory(FakeRemote(), tmp_path),
    )
    final = queue.jobs["j1"]
    assert final["status"] == "failed"
    assert final["ready_lines"] == 1
    assert "boom" in final["error"]


def test_newer_save_supersedes_running_build(tmp_path: Path):
    queue = FakeQueue([_job(status="building")])
    job = dict(queue.jobs["j1"])

    def synth(text: str) -> bytes:
        queue.jobs["j1"]["generation"] = 2  # user saved the campaign again mid-build
        queue.jobs["j1"]["status"] = "queued"
        return _pcm()

    with pytest.raises(JobSuperseded):
        build_job(
            job,
            queue=queue,
            synthesize=synth,
            reference=None,
            lines_for=lambda _c: [f"line {i}" for i in range(6)],
            library_factory=_factory(FakeRemote(), tmp_path),
        )
    assert queue.jobs["j1"]["status"] == "queued"  # newer request left untouched


def test_process_queue_once_handles_all_jobs(tmp_path: Path, monkeypatch):
    import app.voice_library_builder as builder

    remote = FakeRemote()
    queue = FakeQueue([_job(), _job(id="j2", campaign_id="c2")])
    monkeypatch.setattr(builder, "campaign_lines", lambda c: [f"{c} hello"])
    monkeypatch.setattr(builder, "library_for", _factory(remote, tmp_path))
    # build_job's defaults were bound at import; route through module-level names.
    original = builder.build_job

    def _build(job, **kw):
        return original(
            job, lines_for=builder.campaign_lines, library_factory=builder.library_for, **kw
        )

    monkeypatch.setattr(builder, "build_job", _build)
    assert builder.process_queue_once(queue, lambda _t: _pcm(), None) == 2
    assert {j["status"] for j in queue.jobs.values()} == {"ready"}
    assert len(remote.rows) == 2
