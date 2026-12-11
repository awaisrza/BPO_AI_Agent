"""GPU worker that records campaign script lines into the audio library (v2).

The dashboard queues a job (``voice_library_jobs``) every time a campaign is saved.
This worker runs on the GPU host, picks up queued jobs, works out every line the
bot can say for that campaign, records only the lines not already in the library
and uploads them to Supabase Storage.

If the GPU is off, jobs simply wait in the queue and are processed when it starts.

  python run_voice_library_builder.py            # loop forever (GPU host)
  python run_voice_library_builder.py --once     # process the queue, then exit
  python run_voice_library_builder.py --campaign <uuid>   # build one campaign now
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import httpx
from loguru import logger

from .audio_library import AudioLibrary, library_for
from .supabase_client import supabase_config, supabase_headers

TELEPHONY_RATE = 16000
POLL_SEC = float(os.getenv("VOICE_LIBRARY_POLL_SEC", "10") or "10")
# A job stuck in "building" this long (builder crashed / GPU stopped) is picked up again.
STALE_BUILD_MIN = int(os.getenv("VOICE_LIBRARY_STALE_MIN", "15") or "15")
PROGRESS_EVERY = 5


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class JobSuperseded(RuntimeError):
    """The campaign was saved again while we were building; a newer job will run."""


class JobQueue:
    """``voice_library_jobs`` over Supabase REST (service role)."""

    def __init__(self, client: httpx.Client | None = None) -> None:
        self._base, self._key = supabase_config()
        self._client = client or httpx.Client(timeout=30.0)

    def _headers(self, **extra: str) -> dict[str, str]:
        return {**supabase_headers(self._key), **extra}

    def _url(self) -> str:
        return f"{self._base}/rest/v1/voice_library_jobs"

    def request(self, campaign_id: str) -> dict[str, Any]:
        resp = self._client.post(
            f"{self._base}/rest/v1/rpc/request_voice_library_build",
            json={"p_campaign_id": campaign_id},
            headers=self._headers(**{"Content-Type": "application/json"}),
        )
        resp.raise_for_status()
        return resp.json()

    def next_candidates(self) -> list[dict[str, Any]]:
        stale_before = (
            datetime.now(timezone.utc) - timedelta(minutes=STALE_BUILD_MIN)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        resp = self._client.get(
            self._url(),
            params={
                "select": "*",
                "or": f"(status.eq.queued,and(status.eq.building,updated_at.lt.{stale_before}))",
                "order": "requested_at.asc",
                "limit": "5",
            },
            headers=self._headers(),
        )
        resp.raise_for_status()
        return resp.json()

    def claim(self, job: dict[str, Any]) -> dict[str, Any] | None:
        """Atomically move a job to ``building``; ``None`` if someone else got it first."""
        resp = self._client.patch(
            self._url(),
            params={
                "id": f"eq.{job['id']}",
                "generation": f"eq.{job['generation']}",
                "status": f"eq.{job['status']}",
            },
            json={"status": "building", "started_at": _now(), "updated_at": _now(), "error": None},
            headers=self._headers(
                **{"Content-Type": "application/json", "Prefer": "return=representation"}
            ),
        )
        resp.raise_for_status()
        rows = resp.json()
        return rows[0] if rows else None

    def update(self, job: dict[str, Any], **fields: Any) -> None:
        """Patch this generation of the job; raise ``JobSuperseded`` if it was re-queued."""
        resp = self._client.patch(
            self._url(),
            params={"id": f"eq.{job['id']}", "generation": f"eq.{job['generation']}"},
            json={**fields, "updated_at": _now()},
            headers=self._headers(
                **{"Content-Type": "application/json", "Prefer": "return=representation"}
            ),
        )
        resp.raise_for_status()
        if not resp.json():
            raise JobSuperseded(job["campaign_id"])


# --- synthesis ------------------------------------------------------------------


def _pool_url(wait_sec: float = 0.0) -> str | None:
    """Use the running inference pool when there is one (no second model in VRAM).

    The pool takes a few minutes to load after a GPU restart, so wait for it
    before falling back to loading a second Chatterbox locally.
    """
    url = os.getenv("INFERENCE_POOL_URL", "").strip()
    port = os.getenv("INFERENCE_POOL_PORT", "8780") or "8780"
    candidate = url or f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + max(0.0, wait_sec)
    while True:
        try:
            body = httpx.get(f"{candidate.rstrip('/')}/health", timeout=3.0).json()
            if body.get("ok"):
                return candidate
        except Exception:
            pass
        if time.monotonic() >= deadline:
            return url or None
        time.sleep(5)


class LazySynthesizer:
    """Picks pool vs local Chatterbox on the first line, so an idle builder uses no GPU."""

    def __init__(self) -> None:
        self._fn: Callable[..., bytes] | None = None

    def __call__(self, text: str, reference: Any = None) -> bytes:
        if self._fn is None:
            self._fn, _ = make_synthesizer()
        return self._fn(text, reference)


def make_synthesizer() -> tuple[Callable[..., bytes], Any]:
    """Return (synthesize(text, reference=None) -> PCM, default reference) for telephony audio."""
    from .chatterbox_paths import resolve_chatterbox_device, resolve_chatterbox_reference
    from .config import settings

    default_ref = resolve_chatterbox_reference(settings.chatterbox_reference_audio or None)
    pool = _pool_url(wait_sec=float(os.getenv("VOICE_LIBRARY_POOL_WAIT_SEC", "300") or "300"))
    if pool:
        from .inference_client import InferenceClient

        client = InferenceClient(pool)
        logger.info(f"Voice library: recording through inference pool {pool}")

        def _via_pool(text: str, reference: Any = None) -> bytes:
            voice = None if not reference or str(reference) == str(default_ref) else str(reference)
            return client.synthesize_sync(text, sample_rate=TELEPHONY_RATE, telephony=True, voice=voice)

        return _via_pool, default_ref
    reference = default_ref

    from .chatterbox_tts import synthesize_pcm_sync

    device = resolve_chatterbox_device(settings.chatterbox_device or settings.whisper_device or None)
    logger.info(f"Voice library: recording with local Chatterbox (device={device})")

    def _local(text: str, voice_ref: Any = None) -> bytes:
        return synthesize_pcm_sync(
            text=text,
            reference_path=voice_ref or reference,
            device=device,
            exaggeration=settings.chatterbox_exaggeration,
            cfg_weight=settings.chatterbox_cfg_weight,
            sample_rate=TELEPHONY_RATE,
            telephony=True,
        )

    return _local, reference


def campaign_reference(campaign_id: str) -> Any:
    """The campaign's chosen voice (dashboard → campaign → Voice), else the default."""
    from .voices import default_reference, reference_for_script

    try:
        from .supabase_scripts import load_script_for_campaign

        return reference_for_script(load_script_for_campaign(campaign_id))
    except Exception as exc:  # noqa: BLE001 — never block a build on the voice lookup
        logger.warning(f"Voice library: campaign voice lookup failed ({exc}) — default voice")
        return default_reference()


def _takes_reference(fn: Callable[..., bytes]) -> bool:
    import inspect

    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return len(params) >= 2 or any(p.kind == p.VAR_POSITIONAL for p in params.values())


def campaign_lines(campaign_id: str) -> list[str]:
    """Every scripted line a telephony bot can say for this campaign."""
    from .pipeline import _script_cache_lines
    from .supabase_scripts import load_script_for_campaign

    script = load_script_for_campaign(campaign_id)
    return _script_cache_lines(script, telephony=True)


# --- one job ----------------------------------------------------------------------


def build_job(
    job: dict[str, Any],
    *,
    queue: JobQueue,
    synthesize: Callable[[str], bytes],
    reference: Any,
    lines_for: Callable[[str], list[str]] = campaign_lines,
    library_factory: Callable[..., AudioLibrary | None] = library_for,
    reference_for: Callable[[str], Any] | None = None,
) -> dict[str, int]:
    campaign_id = job["campaign_id"]
    lines = lines_for(campaign_id)
    if reference_for is not None:
        reference = reference_for(campaign_id)
    if _takes_reference(synthesize):
        base_synth = synthesize

        def synthesize(text: str) -> bytes:  # noqa: F811 — bind this campaign's voice
            return base_synth(text, reference)
    library = library_factory(
        org_id=job["org_id"],
        sample_rate=TELEPHONY_RATE,
        telephony=True,
        reference_path=reference,
    )
    if library is None:
        raise RuntimeError("Audio library is disabled (AUDIO_LIBRARY_ENABLED=false)")

    loaded = library.load(lines)
    total = loaded.total
    ready = len(loaded.cache)
    queue.update(
        job,
        voice_id=library.profile.voice_id,
        total_lines=total,
        ready_lines=ready,
        new_lines=0,
    )
    logger.info(
        f"Voice library job {campaign_id}: {ready}/{total} already recorded, "
        f"{len(loaded.missing)} to record"
    )

    def _progress(done: int, todo: int) -> None:
        if done % PROGRESS_EVERY == 0 or done == todo:
            queue.update(job, ready_lines=ready + done, new_lines=done)

    recorded, failed = library.fill_missing(loaded.missing, synthesize, on_progress=_progress)
    ready_now = ready + len(recorded)
    if failed:
        queue.update(
            job,
            status="failed",
            ready_lines=ready_now,
            new_lines=len(recorded),
            finished_at=_now(),
            error=f"{len(failed)} line(s) could not be recorded; bots will speak them live. "
            f"First: {failed[0][:80]}",
        )
    else:
        queue.update(
            job,
            status="ready",
            ready_lines=ready_now,
            new_lines=len(recorded),
            finished_at=_now(),
            error=None,
        )
    logger.info(
        f"Voice library job {campaign_id}: done — {ready_now}/{total} ready, "
        f"{len(recorded)} new, {len(failed)} failed"
    )
    return {"total": total, "ready": ready_now, "new": len(recorded), "failed": len(failed)}


def process_queue_once(
    queue: JobQueue,
    synthesize: Callable[[str], bytes],
    reference: Any,
) -> int:
    """Process every claimable job. Returns how many jobs were handled."""
    handled = 0
    while True:
        claimed = None
        for candidate in queue.next_candidates():
            claimed = queue.claim(candidate)
            if claimed:
                break
        if not claimed:
            return handled
        handled += 1
        try:
            build_job(
                claimed,
                queue=queue,
                synthesize=synthesize,
                reference=reference,
                reference_for=campaign_reference,
            )
        except JobSuperseded:
            logger.info(f"Voice library job {claimed['campaign_id']}: superseded by a newer save")
        except Exception as exc:  # noqa: BLE001
            logger.exception(f"Voice library job {claimed['campaign_id']} failed: {exc}")
            try:
                queue.update(claimed, status="failed", finished_at=_now(), error=str(exc)[:500])
            except Exception:
                pass


def run_builder(*, once: bool = False, campaign_id: str | None = None) -> None:
    from .chatterbox_paths import resolve_chatterbox_reference
    from .config import settings

    queue = JobQueue()
    reference = resolve_chatterbox_reference(settings.chatterbox_reference_audio or None)
    synthesize = LazySynthesizer()
    if campaign_id:
        queue.request(campaign_id)
        logger.info(f"Queued voice library build for campaign {campaign_id}")
    logger.info("Voice library builder started")
    while True:
        try:
            process_queue_once(queue, synthesize, reference)
        except Exception as exc:  # noqa: BLE001 — Supabase hiccup; keep looping
            logger.warning(f"Voice library builder: queue error: {exc}")
        if once or campaign_id:
            return
        time.sleep(POLL_SEC)
