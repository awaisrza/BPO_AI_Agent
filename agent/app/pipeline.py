"""Pipecat pipeline wiring: VAD -> STT -> FronterProcessor -> SpeechRenderer -> TTS.

The FronterProcessor turns final transcriptions into bot replies via the conversation engine and
triggers ViciDial actions (warm transfer / disposition) when the FSM decides to.

All bot speech passes through SpeechRendererNode (short spoken chunks + pauses) before TTS.
BargeInProcessor stops TTS when the caller speaks over the bot.

For local testing, pass ``mic_test=True`` to skip ViciDial and use your laptop mic/speakers.

Voice backends (``VOICE_BACKEND`` env):
  - ``managed`` (default): Deepgram STT + Fish Audio TTS — pilot / no GPU
  - ``chatterbox``: faster-whisper STT + Chatterbox Turbo TTS — recommended GPU stack
  - ``gpu``: faster-whisper STT + Piper TTS — legacy / low-quality voice
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from typing import Awaitable, Callable

from loguru import logger

from .config import settings, ScriptConfig
from .conversation import (
    Action,
    ConversationEngine,
    Turn,
    _is_consent,
    _is_qualify_yes,
    _looks_like_question,
)
from .fish_tts import FishAudioTTSService
from .gemini import FALLBACK_REPLY, TELEPHONY_KB_MISS_REPLY
from .knowledge import answer_offscript
from .speech_renderer import (
    BargeInProcessor,
    CallController,
    CallState,
    RtpKeepaliveStartFrame,
    RtpKeepaliveStopFrame,
    SpeechRendererNode,
    iter_chunk_texts,
    prepare_for_speech,
    render_speech,
)
from .vicidial import ViciDialClient

try:
    from pipecat.audio.vad.silero import SileroVADAnalyzer
    from pipecat.audio.vad.vad_analyzer import VADParams
    from pipecat.frames.frames import (
        AudioRawFrame,
        BotStoppedSpeakingFrame,
        EndFrame,
        InputAudioRawFrame,
        InterimTranscriptionFrame,
        InterruptionFrame,
        StartFrame,
        SystemFrame,
        TranscriptionFrame,
        TTSSpeakFrame,
        VADUserStoppedSpeakingFrame,
    )
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.processors.audio.vad_processor import VADProcessor
    from pipecat.processors.frame_processor import FrameProcessor
    from pipecat.services.deepgram.stt import DeepgramSTTService
    PIPECAT_AVAILABLE = True
except Exception:  # pragma: no cover - allows the FSM/tests to run without Pipecat installed
    PIPECAT_AVAILABLE = False
    FrameProcessor = object  # type: ignore


_STT_IGNORE = frozenset({
    "you",
    "the",
    "a",
    "an",
    "oh",
    "um",
    "uh",
    "hmm",
    "bye",
    "thanks",
    "thank you",
    ".",
    "..",
    "...",
})


_STT_GREETING_FIXES = {
    "i'm dead": "I'm good",
    "im dead": "I'm good",
    "i am dead": "I am good",
    "i'm good.": "I'm good",
    "yes.": "yes",
    "yeah.": "yeah",
    "yep.": "yep",
    "no.": "no",
    "nope.": "nope",
    "okay.": "okay",
    "ok.": "okay",
    "hello.": "hello",
    "hi.": "hi",
    "being good": "I'm good",
    "been good": "I'm good",
    "doing good": "I'm good",
}


def _is_bare_yes_stt(text: str) -> bool:
    """True for short yes/okay — not 'Yes, I have' / 'Yes, I do' elaborations."""
    t = (text or "").strip().lower().rstrip(".!?")
    return t in ("yes", "yeah", "yep", "sure", "ok", "okay", "go ahead", "correct")


def _is_yes_elaboration(text: str) -> bool:
    """Whisper often expands bare yes into 'Yes, I have' / 'Yes, I do'."""
    t = (text or "").strip().lower().rstrip(".!?")
    if _is_bare_yes_stt(t):
        return False
    if not t.startswith(("yes", "yeah", "yep", "sure")):
        return False
    # Match 'have' / 'i do' even with odd comma spacing from Whisper.
    compact = t.replace(",", " ")
    return any(
        marker in compact
        for marker in (
            " have",
            " i have",
            " i've",
            " i got",
            " i do",
            " i make",
            " already",
        )
    ) or compact.endswith(" have")


def _normalize_caller_stt(text: str) -> str:
    key = text.strip().lower().rstrip(".")
    return _STT_GREETING_FIXES.get(key, text)


_CANT_HEAR_MARKERS = (
    "can't hear",
    "cannot hear",
    "can you hear",
    "can't fear",  # common STT mangling of "can't hear"
    "can't share you",
    "i don't hear",
    "don't you hear",
    "do you hear me",
    "not hearing",
    "are you there",
)


def _is_cant_hear(text: str) -> bool:
    u = (text or "").strip().lower()
    return any(marker in u for marker in _CANT_HEAR_MARKERS)


def _is_meaningful_caller_text(text: str) -> bool:
    t = text.strip().lower().rstrip(".!?")
    if len(t) < 2:
        return False
    if t in _STT_IGNORE:
        return False
    words = [w for w in t.replace(",", " ").split() if w]
    # Bare ages ("65", "82") must pass — single 2-digit tokens were dropped before.
    if len(words) == 1 and words[0].isdigit() and 18 <= int(words[0]) <= 120:
        return True
    if len(words) == 1 and len(words[0]) <= 2 and words[0] not in {"no", "yes"}:
        return False
    return True


_WHISPER_PHANTOM_UTTERANCES = frozenset(
    {
        "thank you",
        "thanks",
        "thank you.",
        "thanks.",
        "thank you thank you",
        "thanks for watching",
        "you",
        "you can",
        "you can.",
        "the",
        "a",
        "uh",
        "um",
        "bye",
        "bye.",
        "goodbye",
        "goodbye.",
        "alexa",
        "i m here baby",
        "i'm here baby",
        "im here baby",
        "i use camera",
        "okay okay",
    }
)


def _normalize_echo_text(text: str) -> str:
    import re

    cleaned = re.sub(r"[^\w\s]", " ", (text or "").lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def _is_whisper_phantom(text: str) -> bool:
    """Drop common false STT (silence/echo hallucinations), not real answers."""
    t = _normalize_echo_text(text)
    if not t:
        return True
    if t in _WHISPER_PHANTOM_UTTERANCES:
        return True
    # "Thank you. Thank you." / repeated thanks only
    thanks_only = t.replace("thank you", " ").replace("thanks", " ").strip()
    if not thanks_only and "thank" in t:
        return True
    return False


_CALLER_INTENT_WORDS = frozenset(
    {
        "no", "nope", "nah", "not", "don", "dont", "never", "already",
        "stop", "remove", "busy", "wrong", "hear", "interested", "who", "why",
    }
)


def _is_likely_bot_echo(text: str, bot_reply: str) -> bool:
    """True when STT is the bot hearing itself (e.g. 'you can' from 'you qualify')."""
    t = _normalize_echo_text(text)
    b = _normalize_echo_text(bot_reply)
    if not t or not b:
        return False
    verbatim = f" {t} " in f" {b} "
    if verbatim and len(t.split()) >= 3:
        return True
    # Rejections/objections ("No.", "I already have benefits", "not interested") reuse
    # words from the pitch — treating them as echo silently ignored the caller.
    if set(t.split()) & _CALLER_INTENT_WORDS:
        return False
    if verbatim:
        return True
    t_words = t.split()
    b_words = b.split()
    b_set = set(b_words)
    if not t_words:
        return False

    def _word_in_bot(w: str) -> bool:
        if len(w) <= 2:
            return True
        if w in b_set:
            return True
        # Partial hear: "can" inside "qualify", "med" from "medicare"
        return any(
            (len(bw) >= 4 and (bw.startswith(w) or w in bw))
            for bw in b_words
        )

    # Short fragment whose words all appear (or are prefixes) in the bot line.
    if len(t_words) <= 4:
        content = [w for w in t_words if len(w) > 2]
        if content and all(_word_in_bot(w) for w in content):
            return True
    # High token overlap for slightly longer mis-hears of the same sentence.
    content = [w for w in t_words if len(w) > 2]
    if len(content) >= 2:
        overlap = sum(1 for w in content if _word_in_bot(w))
        if overlap >= max(2, int(len(content) * 0.75)):
            return True
    return False


def engine_expects_yes_no_qualify_answer(engine: ConversationEngine) -> bool:
    """True when FSM waits for yes/no (Part A, decisions, consent) — not age."""
    from .conversation import State, _is_age_question

    if engine.state != State.QUALIFY:
        return False
    if not engine._pitch_confirmed:
        return True
    if engine._qualify_idx <= 0:
        return False
    current = engine._active_questions()[engine._qualify_idx - 1]
    # After "Are you 65 or older?" the age question is answered with yes/no too.
    return not engine._is_age_like(current) or engine._age_fallback_asked


def should_telephony_barge_in(text: str, engine: ConversationEngine) -> bool:
    """Stop bot playback on PSTN when the caller asks a real question (KB or off-script)."""
    normalized = _normalize_caller_stt(text)
    if not _is_meaningful_caller_text(normalized):
        return False
    # Part A / decisions / consent: accept yes mid-playback (long pitch or qualify Q).
    if engine_expects_yes_no_qualify_answer(engine):
        if _is_bare_yes_stt(normalized) or _is_yes_elaboration(normalized):
            return True
    if _looks_like_question(normalized):
        return True
    return bool(engine._kb_only_answer(normalized))


class FronterProcessor(FrameProcessor):  # type: ignore[misc]
    def __init__(
        self,
        engine: ConversationEngine,
        vicidial: ViciDialClient | None,
        agent_user: str,
        *,
        mic_test: bool = False,
        call_controller: CallController | None = None,
        telephony: bool = False,
        telephony_phone_test: bool = False,
        vicidial_call_id: str | None = None,
        transfer_preset: str | None = None,
        on_call_should_end: Callable[[str], Awaitable[None]] | None = None,
        is_call_active: Callable[[], bool] | None = None,
    ):
        super().__init__()
        self._engine = engine
        self._vici = vicidial
        self._agent_user = agent_user
        self._vicidial_call_id = (vicidial_call_id or "").strip() or None
        self._transfer_preset = (transfer_preset or "").strip() or None
        self._mic_test = mic_test
        self._telephony = telephony
        self._telephony_phone_test = telephony_phone_test
        self._on_call_should_end = on_call_should_end
        self._is_call_active = is_call_active
        self._opened = False
        self._call = call_controller or CallController()
        self._pending_caller_texts: list[str] = []
        self._followup_reply: str | None = None
        self._caller_buffer: str = ""
        self._flush_task: asyncio.Task | None = None
        if telephony or telephony_phone_test:
            self._caller_flush_delay_s = settings.telephony_caller_flush_delay_s
            self._caller_post_playback_listen_s = settings.telephony_post_playback_listen_s
        else:
            self._caller_flush_delay_s = 0.75
            self._caller_post_playback_listen_s = 0.0
        self.last_activity_monotonic: float = time.monotonic()
        self._caller_listen_until: float = 0.0
        self._caller_answered_during_playback = False
        self._telephony_send_json: Callable[[str], Awaitable[None]] | None = None
        self._telephony_tts: object | None = None
        self._telephony_encoding: str = "PCMU"
        self._telephony_direct_media = False
        self._bot_audio_until: float = 0.0
        self._transfer_started = False
        self._transcript: list[dict[str, str]] = []
        self._discard_early_ack_after_play = False
        self._direct_playback_cancel = asyncio.Event()
        self._playback_fallback_task: asyncio.Task | None = None
        self._greeting_pcm_sent = False
        self._greeting_playing = False
        self._synth_guard_task: asyncio.Task | None = None
        self._joined_pitch_pcm: tuple[str, bytes] | None = None
        self._pitch_pcm_ready = asyncio.Event()
        self._prefetch_lock = asyncio.Lock()
        self._caller_handle_lock = asyncio.Lock()
        # Caller voice activity (VAD/interim STT) — the silence reprompt waits on it.
        self._caller_speaking = False
        self._caller_voice_at = 0.0
        self._long_direct_playback_active = False

    def _bot_reference_text(self) -> str:
        parts = [
            self._engine._last_reply or "",
            self._followup_reply or "",
            self.script_pitch_hint() if hasattr(self, "script_pitch_hint") else "",
        ]
        return " ".join(p for p in parts if p)

    def script_pitch_hint(self) -> str:
        return (self._engine.script.pitch or "") + " " + (self._engine.script.greeting or "")

    def _expects_yes_no_qualify_answer(self) -> bool:
        """True when the FSM is waiting for yes/no (Part A, decisions, consent) — not age."""
        return engine_expects_yes_no_qualify_answer(self._engine)

    def _maybe_stop_playback_for_qualify_yes(self, text: str) -> None:
        """Stop bot playback on yes — but never cut off the joined pitch+Part A utterance."""
        if self._long_direct_playback_active:
            return
        if not (
            self._expects_yes_no_qualify_answer()
            and (_is_bare_yes_stt(text) or _is_yes_elaboration(text))
        ):
            return
        self._direct_playback_cancel.set()
        if self._telephony:
            from .call_trace import trace_call

            trace_call(
                f"=== early yes on qualify — stopping bot playback ({text[:48]!r}) ==="
            )

    def _should_drop_stt_as_echo(self, text: str) -> bool:
        """Drop bot-loopback / Whisper phantoms so fake 'Thank you' never advances the script."""
        if not self._telephony:
            return False
        if _is_whisper_phantom(text):
            return True
        bot = self._bot_reference_text()
        if bot and _is_likely_bot_echo(text, bot):
            return True
        # Acoustic tail after bot audio — short phantoms are almost always echo.
        if self._bot_audio_until and time.monotonic() < self._bot_audio_until:
            t = _normalize_echo_text(text)
            from .conversation import _extract_age_years

            # Never drop a real age during the echo tail.
            if _extract_age_years(text) is not None:
                return False
            # Age preamble fragments ("I am" / "I'm") — wait for the number.
            if t in {"i am", "im", "i m", "i'm"} or t.endswith(" years old"):
                return False
            # Part A / decisions / consent: bare "yes" is the real answer — callers
            # often reply as the bot finishes; dropping it caused silence until
            # they said "yes I have" after the echo window expired.
            if self._expects_yes_no_qualify_answer():
                if _is_bare_yes_stt(text) or _is_yes_elaboration(text):
                    return False
            if set(t.split()) & _CALLER_INTENT_WORDS:
                return False
            # Mid-playback short acks on age asks — usually echo or impatience.
            if len(t.split()) <= 4 and not _is_cant_hear(text):
                return True
        return False

    def _mark_bot_audio_window(self, duration_ms: int = 0) -> None:
        # Hold off STT briefly after speech so line echo is not treated as the caller.
        tail_s = settings.telephony_echo_tail_s if self._telephony else 0.55
        self._bot_audio_until = time.monotonic() + max(0, duration_ms) / 1000.0 + tail_s

    def _snappy_caller_answer(self, text: str) -> bool:
        """Answers that should not sit behind a long post-bot listen pause."""
        from .conversation import _extract_age_years

        t = (text or "").strip()
        if not t:
            return False
        if _is_bare_yes_stt(t) or _is_yes_elaboration(t):
            return True
        if _extract_age_years(t) is not None:
            return True
        if _looks_like_question(t):
            return True
        return False

    def _schedule_post_playback_listen(self, *, buffer_text: str = "") -> None:
        """Dead air after bot speech — shorter when the caller already spoke."""
        from .conversation import State, _is_age_question

        base = self._caller_post_playback_listen_s
        if (
            self._telephony
            and self._engine.state == State.QUALIFY
            and self._engine._qualify_idx > 0
        ):
            current = self._engine._active_questions()[self._engine._qualify_idx - 1]
            if _is_age_question(current):
                base = max(base, 0.28)
        if self._caller_answered_during_playback:
            listen_s = min(base, 0.06)
        elif buffer_text.strip() and self._snappy_caller_answer(buffer_text):
            listen_s = min(base, 0.10)
        else:
            listen_s = base
        self._caller_listen_until = time.monotonic() + listen_s

    async def _wait_caller_listen_window(self, text: str = "") -> None:
        """Brief pause after bot speech so PSTN echo does not flush as the caller."""
        if not self._telephony or self._caller_post_playback_listen_s <= 0:
            return
        if text.strip() and self._snappy_caller_answer(text):
            return
        if self._caller_answered_during_playback:
            return
        wait = self._caller_listen_until - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)

    def _apply_telephony_followup_policy(
        self, turn: Turn, followup: str | None
    ) -> tuple[Turn, str | None]:
        """On ViciDial direct PCM, never chain KB/objection follow-ups without listening."""
        if not self._telephony_direct_media or not (followup or "").strip():
            return turn, followup
        from .conversation import State

        reply = (turn.reply or "").strip()
        fu = followup.strip()
        if fu.lower() in reply.lower():
            return turn, None
        # Pre-consent pitch: merge trailing consent question into one utterance.
        if self._engine.state == State.QUALIFY and not self._engine._pitch_confirmed:
            merged = f"{reply.rstrip('.!?')}. {fu}".strip()
            return Turn(merged, turn.action), None
        logger.info(f"BOT follow-up deferred (listen first): {fu[:64]!r}")
        return turn, None

    def set_direct_telephony_media(
        self,
        *,
        send_json: Callable[[str], Awaitable[None]],
        tts: object | None = None,
        encoding: str = "PCMU",
    ) -> None:
        """Wire the AudioSocket/Telnyx WS sender so FSM replies use the same bulk PCM path as greeting."""
        self._telephony_send_json = send_json
        self._telephony_tts = tts
        self._telephony_encoding = (encoding or "PCMU").strip() or "PCMU"
        self._telephony_direct_media = True

    def _cancel_synth_guard_task(self) -> None:
        if self._synth_guard_task and not self._synth_guard_task.done():
            self._synth_guard_task.cancel()
        self._synth_guard_task = None

    def _start_synth_guard_task(self) -> None:
        """Keep outbound RTP on the bridge while sync TTS runs in a worker thread."""
        if not (
            self._telephony_direct_media and self._telephony_send_json is not None
        ):
            return
        self._cancel_synth_guard_task()
        send_json = self._telephony_send_json
        encoding = self._telephony_encoding

        async def _guard() -> None:
            from .telnyx_media import send_direct_silence_keepalive

            try:
                while True:
                    await send_direct_silence_keepalive(
                        send_json,
                        duration_ms=600,
                        encoding=encoding,
                    )
                    await asyncio.sleep(0.45)
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.debug(f"Synth guard keepalive stopped: {exc}")

        self._synth_guard_task = asyncio.create_task(_guard())

    def _build_direct_pcm_prepared(self, reply: str) -> list[tuple[str, bytes]]:
        from .speech_renderer import SpeechChunk, render_speech_telephony
        from .telnyx_media import (
            _synthesize_line,
            greeting_pcm_from_cache,
            lookup_pcm_in_tts_cache,
        )

        whole = lookup_pcm_in_tts_cache(self._telephony_tts, reply)
        if whole:
            return [(reply.strip(), whole)]

        if settings.telephony_single_utterance:
            chunks = [SpeechChunk(text=reply, pause_after_ms=0)]
        else:
            chunks = render_speech_telephony(
                reply, max_words=settings.telephony_utterance_max_words
            )
        if not chunks:
            chunks = [SpeechChunk(text=reply, pause_after_ms=0)]

        prepared: list[tuple[str, bytes]] = []
        for chunk in chunks:
            line = chunk.text.strip()
            if not line:
                continue
            pcm = greeting_pcm_from_cache(
                self._telephony_tts,
                line,
                telephony_max_words=settings.telephony_utterance_max_words,
            )
            if not pcm:
                pcm = _synthesize_line(line, tts=self._telephony_tts)
                if pcm is not None:
                    cache = getattr(self._telephony_tts, "_cache", None)
                    if isinstance(cache, dict):
                        cache[line] = pcm
            if pcm:
                prepared.append((line, pcm))
        return prepared

    async def prefetch_joined_pitch_pcm(self) -> None:
        """Pre-synthesize joined pitch+Part A (background; do not block greeting)."""
        if self._telephony_tts is None:
            return
        if self._joined_pitch_pcm:
            self._pitch_pcm_ready.set()
            return
        async with self._prefetch_lock:
            if self._joined_pitch_pcm:
                self._pitch_pcm_ready.set()
                return
            preview = self._engine.joined_pitch_reply_preview().strip()
            if not preview:
                return
            if self._telephony:
                from .call_trace import trace_call

                trace_call("=== pre-warm joined pitch begin ===")
            try:
                prepared = await asyncio.to_thread(
                    self._build_direct_pcm_prepared, preview
                )
                if not prepared:
                    if self._telephony:
                        from .call_trace import trace_call

                        trace_call(
                            "=== WARNING: pre-warm joined pitch produced no PCM ==="
                        )
                    return
                pcm = b"".join(chunk for _, chunk in prepared)
                self._joined_pitch_pcm = (preview, pcm)
                self._pitch_pcm_ready.set()
                if self._telephony:
                    from .call_trace import trace_call

                    trace_call(
                        f"=== pre-warmed joined pitch PCM ({len(preview)} chars, "
                        f"{len(pcm)} bytes) ==="
                    )
            except Exception as exc:
                logger.warning(f"Joined pitch pre-warm failed: {exc}")

    def _joined_pitch_pcm_for_reply(self, reply: str) -> tuple[str, bytes] | None:
        """Match pre-warmed joined pitch bytes to the FSM line (preview may differ slightly)."""
        stored = self._joined_pitch_pcm
        if not stored or not stored[1]:
            return None
        preview = self._engine.joined_pitch_reply_preview().strip()
        rs = reply.strip()
        ps = stored[0].strip()
        if rs == ps or rs == preview or ps == preview:
            return stored
        if len(stored[1]) > 48_000 and preview and (rs in preview or preview in rs):
            return stored
        return None

    async def _wait_for_joined_pitch_pcm(self, reply: str, *, timeout_s: float = 3.0) -> None:
        preview = self._engine.joined_pitch_reply_preview().strip()
        if reply.strip() != preview or self._joined_pitch_pcm:
            return
        if not self._pitch_pcm_ready.is_set():
            if self._telephony:
                from .call_trace import trace_call

                trace_call(
                    f"=== waiting for joined pitch PCM (up to {timeout_s:.0f}s) ==="
                )
            asyncio.create_task(self.prefetch_joined_pitch_pcm())
        try:
            await asyncio.wait_for(self._pitch_pcm_ready.wait(), timeout=timeout_s)
        except asyncio.TimeoutError:
            if self._telephony:
                from .call_trace import trace_call

                trace_call(
                    f"=== WARNING: joined pitch PCM not ready after {timeout_s:.0f}s "
                    "— synthesizing on speak ==="
                )
            await self.prefetch_joined_pitch_pcm()

    def record_bot(self, text: str) -> None:
        line = (text or "").strip()
        if line:
            self._transcript.append({"role": "bot", "text": line})

    def record_caller(self, text: str) -> None:
        line = (text or "").strip()
        if line:
            self._transcript.append({"role": "caller", "text": line})

    def get_transcript(self) -> list[dict[str, str]]:
        return list(self._transcript)

    async def _speak_bot_text(self, text: str) -> bool:
        """Play bot reply — direct bulk PCM on ViciDial, else pipeline TTS."""
        reply = (text or "").strip()
        if not reply:
            return False
        self.record_bot(reply)
        if self._greeting_playing:
            logger.info("Skipping bot speak during greeting playback")
            return False
        self._caller_listen_until = 0.0
        self._caller_answered_during_playback = False
        if (
            self._telephony_direct_media
            and self._telephony_send_json is not None
            and self._telephony_tts is not None
        ):
            import audioop

            from .chatterbox_tts import TELEPHONY_PIPELINE_RATE
            from .telnyx_media import send_direct_bulk_pcm
            from .call_trace import trace_call

            # Stay PROCESSING while synthesizing — do NOT enter SPEAKING until
            # PCM is ready. Entering SPEAKING early caused post–Part A silence
            # while STT queued, then a qualify burst on BSSF.
            self._call.on_processing()
            self._touch_activity()
            self._direct_playback_cancel.clear()
            trace_call(
                f"=== bot speak begin (direct, {len(reply)} chars): {reply[:240]!r} ==="
            )
            await self._wait_for_joined_pitch_pcm(reply)
            stored = self._joined_pitch_pcm_for_reply(reply)
            if stored:
                prepared = [(reply.strip(), stored[1])]
                self._joined_pitch_pcm = None
                trace_call(
                    f"=== direct speak using pre-warmed PCM ({len(stored[1])} bytes) ==="
                )
            else:
                self._start_synth_guard_task()
                try:
                    prepared = await asyncio.to_thread(
                        self._build_direct_pcm_prepared, reply
                    )
                finally:
                    self._cancel_synth_guard_task()

            if self._direct_playback_cancel.is_set():
                trace_call("=== WARNING: direct speak cancelled before send ===")
                return False

            if not prepared:
                trace_call(
                    f"=== WARNING: no direct PCM for full reply ({len(reply)} chars) "
                    f"— pipeline TTS fallback: {reply[:72]!r} ==="
                )
                # Keep turn closed until pipeline TTS BSSF (do not complete early).
                self._call.begin_bot_reply(1)
                if PIPECAT_AVAILABLE:
                    await self.push_frame(RtpKeepaliveStopFrame())
                await self.push_frame(TTSSpeakFrame(reply))
                self._schedule_pipeline_tts_playback_fallback(reply)
                return False

            # Age asks only: discard mid-synth bare yes so it doesn't skip the number.
            # Part A / decisions expect bare yes — never discard those.
            from .conversation import State, _is_age_question

            self._discard_early_ack_after_play = False
            if (
                self._engine.state == State.QUALIFY
                and self._engine._pitch_confirmed
                and self._engine._qualify_idx > 0
                and len(reply.split()) <= 14
            ):
                current = self._engine._active_questions()[self._engine._qualify_idx - 1]
                self._discard_early_ack_after_play = _is_age_question(current)

            self._call.begin_bot_reply(1)
            self._touch_activity()

            sent_any = False
            # Direct PCM bypasses pipecat output — push_frame here can deadlock
            # when _handle_caller runs in a background task.
            if settings.telephony_single_utterance and len(prepared) > 1:
                combined_pcm = b"".join(pcm for _, pcm in prepared)
                prepared = [(reply, combined_pcm)]
            total_duration_ms = 0
            self._long_direct_playback_active = any(
                len(pcm) > 48_000 for _, pcm in prepared
            )
            try:
                for line, pcm in prepared:
                    if self._direct_playback_cancel.is_set():
                        break
                    peak = audioop.max(pcm, 2) if pcm else 0
                    if peak < 80:
                        trace_call(
                            f"=== WARNING: direct PCM near-silence (peak={peak}) "
                            f"for {line[:72]!r} ==="
                        )
                    long_play = len(pcm) > 48_000
                    if long_play:
                        # Same one-shot WS path as the greeting (audible on ViciDial).
                        duration_ms = await send_direct_bulk_pcm(
                            self._telephony_send_json,
                            pcm,
                            sample_rate=TELEPHONY_PIPELINE_RATE,
                            encoding=self._telephony_encoding,
                            pace=False,
                        )
                        bulk_label = "pitch bulk"
                        if (
                            duration_ms > 0
                            and not self._direct_playback_cancel.is_set()
                        ):
                            trace_call(
                                f"=== pitch acoustic wait (~{duration_ms}ms) ==="
                            )
                            remaining_s = duration_ms / 1000.0
                            while (
                                remaining_s > 0
                                and not self._direct_playback_cancel.is_set()
                            ):
                                step = min(2.0, remaining_s)
                                await asyncio.sleep(step)
                                remaining_s -= step
                                self._touch_activity()
                            trace_call("=== pitch acoustic wait done ===")
                    else:
                        duration_ms = await send_direct_bulk_pcm(
                            self._telephony_send_json,
                            pcm,
                            sample_rate=TELEPHONY_PIPELINE_RATE,
                            encoding=self._telephony_encoding,
                            pace=True,
                        )
                        bulk_label = "single bulk"
                    if duration_ms <= 0:
                        trace_call(
                            f"=== WARNING: direct reply 0ms: {line[:72]!r} "
                            f"({len(pcm)} pcm bytes) ==="
                        )
                        continue
                    total_duration_ms += duration_ms
                    trace_call(
                        f"=== direct reply sent (~{duration_ms}ms, {bulk_label}, "
                        f"{len(pcm)} bytes, peak={peak}): {line[:72]!r} ==="
                    )
                    sent_any = True
            finally:
                self._long_direct_playback_active = False

            if sent_any and total_duration_ms > 0:
                self._mark_bot_audio_window(total_duration_ms)

            if not sent_any and not self._direct_playback_cancel.is_set():
                trace_call(
                    f"=== WARNING: direct PCM send failed — pipeline TTS: "
                    f"{reply[:72]!r} ==="
                )
                await self.push_frame(TTSSpeakFrame(reply))
                self._schedule_pipeline_tts_playback_fallback(reply)
                return False

            if self._direct_playback_cancel.is_set():
                trace_call(
                    "=== direct speak cancelled — still completing playback "
                    "to flush queued caller ==="
                )
            await self._complete_direct_bot_playback(after_bot_audio=True)
            return not self._direct_playback_cancel.is_set()
        await self.push_frame(TTSSpeakFrame(reply))
        if self._telephony:
            self._schedule_pipeline_tts_playback_fallback(reply)
        return True

    def _touch_activity(self) -> None:
        self.last_activity_monotonic = time.monotonic()

    def _call_live(self) -> bool:
        return self._is_call_active is None or self._is_call_active()

    async def _start_telephony_keepalive(self, *, direct_silence: bool = False) -> None:
        # ViciDial uses direct WS PCM — pipecat keepalive frames can deadlock
        # push_frame from background caller-handle tasks (silence after pitch reply).
        if self._telephony_direct_media:
            if direct_silence and self._telephony_send_json is not None:
                from .telnyx_media import send_direct_silence_keepalive

                try:
                    await send_direct_silence_keepalive(
                        self._telephony_send_json,
                        encoding=self._telephony_encoding,
                    )
                    if self._telephony:
                        from .call_trace import trace_call

                        trace_call(
                            "=== telephony direct silence keepalive sent ==="
                        )
                except Exception as exc:
                    logger.warning(f"Direct silence keepalive failed: {exc}")
            return
        if self._telephony and PIPECAT_AVAILABLE:
            await self.push_frame(RtpKeepaliveStartFrame())
        if (
            direct_silence
            and self._telephony_send_json is not None
        ):
            from .telnyx_media import send_direct_silence_keepalive

            try:
                await send_direct_silence_keepalive(
                    self._telephony_send_json,
                    encoding=self._telephony_encoding,
                )
                if self._telephony:
                    from .call_trace import trace_call

                    trace_call("=== telephony direct silence keepalive sent ===")
            except Exception as exc:
                logger.warning(f"Direct silence keepalive failed: {exc}")

    def _cancel_playback_fallback_task(self) -> None:
        if self._playback_fallback_task and not self._playback_fallback_task.done():
            self._playback_fallback_task.cancel()
        self._playback_fallback_task = None

    def _schedule_pipeline_tts_playback_fallback(self, reply: str) -> None:
        """BSSF often never reaches this processor — flush queued yes after est. duration."""
        if not PIPECAT_AVAILABLE:
            return
        self._cancel_playback_fallback_task()
        words = max(1, len((reply or "").split()))
        est_s = max(1.8, words * 0.38 + 0.55)

        async def _fallback() -> None:
            try:
                await asyncio.sleep(est_s)
                if self._call.can_accept_caller():
                    return
                await self._complete_direct_bot_playback()
            except asyncio.CancelledError:
                pass

        self._playback_fallback_task = asyncio.create_task(_fallback())

    async def _complete_direct_bot_playback(self, *, after_bot_audio: bool = False) -> None:
        """End direct bulk PCM the same way pipeline TTS ends (local BSSF handling).

        push_frame(BSSF, DOWNSTREAM) never reaches this processor — follow-ups stayed
        silent and STT queued mid-utterance dumped later as a rapid qualify burst.

        after_bot_audio: True right after pitch/reply PCM — do not blast silence on the
        bridge (it floods the AudioSocket queue and drops the speech you just sent).
        """
        self._cancel_playback_fallback_task()
        self._touch_activity()
        # Playback is done — do not echo-drop queued yes/answers in the 0.55s tail.
        self._bot_audio_until = 0.0
        # After AGE asks only: drop bare mid-playback yes/okay so they don't
        # skip the number. On Part A / decisions, bare "yes" IS the answer —
        # keep it (discarding caused silence until caller said "yes I have").
        if self._discard_early_ack_after_play and self._pending_is_early_ack_only():
            dropped = len(self._pending_caller_texts)
            self._pending_caller_texts.clear()
            self._discard_early_ack_after_play = False
            if dropped and self._telephony:
                from .call_trace import trace_call

                trace_call(
                    f"=== discarded {dropped} early-ack STT after age ask "
                    "(waiting for real answer) ==="
                )
        else:
            self._discard_early_ack_after_play = False
        if self._telephony:
            from .call_trace import trace_call

            trace_call(
                f"=== bot playback complete (direct) pending={len(self._pending_caller_texts)} "
                f"followup={bool(self._followup_reply)} ==="
            )
        # Always release the caller turn and flush queued yes/answers here.
        # Relying only on BSSF left bare "yes" stuck after Part A / decisions.
        self._call.finish_bot_playback()
        await self._start_telephony_keepalive(direct_silence=not after_bot_audio)
        self._move_pending_to_buffer()
        buf = self._caller_buffer.strip()
        self._schedule_post_playback_listen(buffer_text=buf)
        if buf:
            if self._telephony:
                from .call_trace import trace_call

                wait_s = max(0.0, self._caller_listen_until - time.monotonic())
                trace_call(
                    f"=== listening for caller ({wait_s:.2f}s) "
                    f"before flush: {buf[:80]!r} ==="
                )
            await self._wait_caller_listen_window(buf)
            if self._telephony:
                from .call_trace import trace_call

                trace_call(
                    f"=== flushing queued caller after playback: "
                    f"{self._caller_buffer[:80]!r} ==="
                )
            # Defer — we are often invoked from VAD flush inside process_frame;
            # nested _handle_caller there must not block the frame processor.
            asyncio.create_task(self._flush_caller_buffer())
            return
        if self._followup_reply and self._telephony_direct_media:
            logger.info(
                f"Dropping auto follow-up on telephony direct: "
                f"{self._followup_reply[:64]!r}"
            )
            self._followup_reply = None
        # Do not await process_frame(BotStoppedSpeakingFrame) here — VAD/flush paths
        # call us from inside process_frame; nested process_frame deadlocks STT.
        if self._telephony and self._has_pending_caller():
            from .call_trace import trace_call

            trace_call("=== caller turn open — scheduling post-playback flush ===")
            asyncio.create_task(self._flush_caller_buffer())

    async def on_direct_greeting_complete(self) -> None:
        """Opening line played via direct bulk PCM — match normal TTS end-of-playback."""
        self._greeting_playing = False
        self._engine.mark_greeting_playback_done()
        logger.info("Direct bulk greeting finished — releasing caller turn")
        # Drop STT captured during the greeting (echo of our own voice) so we do not
        # jump straight into the pitch without hearing the caller.
        dropped = len(self._pending_caller_texts) + (
            1 if self._caller_buffer.strip() else 0
        )
        self._pending_caller_texts.clear()
        self._caller_buffer = ""
        self._cancel_flush_task()
        if dropped and self._telephony:
            from .call_trace import trace_call

            trace_call(
                f"=== greeting done — discarded {dropped} echo STT fragment(s); waiting for caller ==="
            )
        if self._telephony:
            from .call_trace import trace_call

            trace_call("=== greeting done — opening caller turn (keepalive on) ===")
        await self._start_telephony_keepalive(direct_silence=True)
        if not self._joined_pitch_pcm:
            asyncio.create_task(self.prefetch_joined_pitch_pcm())
        await self._complete_direct_bot_playback()

    async def _interrupt_and_handle_caller(self, text: str, direction) -> None:  # type: ignore[no-untyped-def]
        """Stop current TTS and answer the caller immediately (telephony KB/questions)."""
        logger.info(f"Telephony barge-in — answering caller: {text[:64]!r}")
        self._cancel_flush_task()
        self._followup_reply = None
        self._direct_playback_cancel.set()
        self._call.on_interruption()
        await self.push_frame(InterruptionFrame(), direction)
        await asyncio.sleep(0.05)
        self._call.finish_bot_playback()
        await self._start_telephony_keepalive()
        merged = text.strip()
        if self._pending_caller_texts:
            self._pending_caller_texts.append(merged)
            collapsed = self._collapse_caller_queue()
            if collapsed:
                merged = collapsed
        await self._handle_caller(_normalize_caller_stt(merged))

    def _maybe_barge_in_for_caller(self, text: str) -> bool:
        if not self._telephony:
            return False
        # Joined pitch is ~8s — never barge (yes / "already have" KB / etc.). Queue STT.
        if self._long_direct_playback_active:
            return False
        return should_telephony_barge_in(text, self._engine)

    def _coerce_qualify_yes_stt(self, text: str) -> str:
        """Collapse Whisper 'Yes, I have/do' to bare Yes on pitch-ack / Part A / decisions."""
        from .conversation import State, _is_age_question

        if not text.strip():
            return text
        if self._engine.state != State.QUALIFY:
            return text
        # Pre-consent (after pitch body): yes elaborations still count as consent.
        if not self._engine._pitch_confirmed:
            if _is_yes_elaboration(text):
                return "Yes"
            return text
        if self._engine._qualify_idx <= 0:
            return text
        current = self._engine._active_questions()[self._engine._qualify_idx - 1]
        if _is_age_question(current):
            return text
        if _is_yes_elaboration(text):
            return "Yes"
        return text

    def _merge_transcripts(self, prev: str, new: str) -> str:
        prev_s, new_s = prev.strip(), new.strip()
        if not prev_s:
            return new_s
        if not new_s:
            return prev_s
        # Keep bare yes — Whisper often expands it to "Yes, I have" / "Yes, I do".
        if _is_bare_yes_stt(prev_s) and _is_yes_elaboration(new_s):
            return prev_s
        if _is_bare_yes_stt(new_s) and _is_yes_elaboration(prev_s):
            return new_s
        pl, nl = prev_s.lower(), new_s.lower()
        if nl in pl:
            return prev_s
        if pl in nl:
            return new_s
        # "I am." + "61" / "I am" + "92" → one age answer for the qualify FSM.
        from .conversation import _extract_age_years

        if _extract_age_years(prev_s) is None and _extract_age_years(new_s) is not None:
            if pl.rstrip(".!") in {"i am", "i'm", "im", "age", "years"} or pl.endswith(
                ("i am", "i'm", "im")
            ):
                return f"{prev_s.rstrip('.!')} {new_s}".strip()
        if _extract_age_years(f"{prev_s} {new_s}") is not None:
            if _extract_age_years(prev_s) is None or _extract_age_years(new_s) is None:
                return f"{prev_s} {new_s}".strip()
        # Keep both — never drop an earlier answer for a longer clarification.
        return f"{prev_s} {new_s}"

    def _buffer_caller_text(self, text: str) -> None:
        text = self._coerce_qualify_yes_stt(text)
        if not text.strip():
            return
        self._caller_buffer = self._merge_transcripts(self._caller_buffer, text)

    def _has_pending_caller(self) -> bool:
        return bool(self._pending_caller_texts) or bool(self._caller_buffer.strip())

    def _cancel_flush_task(self) -> None:
        if self._flush_task and not self._flush_task.done():
            self._flush_task.cancel()
        self._flush_task = None

    def _caller_flush_delay_s_effective(self) -> float:
        """Wait for Whisper to finish phrases like 'yes I have' / 'I'm 82 years old'."""
        from .conversation import State, _extract_age_years, _is_age_question

        base = self._caller_flush_delay_s
        if not self._telephony:
            return base
        buf = self._caller_buffer.strip()
        if buf and _extract_age_years(buf) is None:
            pre = buf.lower().rstrip(".!?")
            if pre in {"i am", "im", "i'm", "i m"}:
                return max(base, 0.72)
        if (
            self._engine.state == State.QUALIFY
            and self._engine._qualify_idx > 0
        ):
            current = self._engine._active_questions()[self._engine._qualify_idx - 1]
            if _is_age_question(current):
                return max(base, 0.48)
        return max(base, 0.22)

    def _schedule_caller_flush(self) -> None:
        if not PIPECAT_AVAILABLE:
            return
        self._cancel_flush_task()
        delay_s = self._caller_flush_delay_s_effective()

        async def _delayed_flush() -> None:
            try:
                await asyncio.sleep(delay_s)
            except asyncio.CancelledError:
                return
            # Only the debounce sleep is cancellable. Once flushing starts it may run
            # the bot reply (pitch acoustic wait); a later STT reschedule must not
            # cancel it, or CallController stays SPEAKING for the rest of the call.
            if self._flush_task is asyncio.current_task():
                self._flush_task = None
            try:
                await self._flush_caller_buffer()
            except Exception:  # noqa: BLE001
                logger.exception("Caller flush failed")

        self._flush_task = asyncio.create_task(_delayed_flush())

    async def _flush_caller_buffer(self) -> None:
        self._cancel_flush_task()
        if not self._call.can_accept_caller():
            # Turn still closed (bot still speaking) — retry shortly; don't orphan.
            if self._caller_buffer.strip():
                if self._telephony:
                    from .call_trace import trace_call

                    trace_call(
                        f"=== flush deferred (state={self._call.state.value}): "
                        f"{self._caller_buffer[:64]!r} ==="
                    )
                self._schedule_caller_flush()
            return
        text = self._caller_buffer.strip()
        if self._telephony:
            from .conversation import _extract_age_years

            pre = text.lower().rstrip(".!?")
            if _extract_age_years(text) is None and pre in {
                "i am",
                "im",
                "i'm",
                "i m",
            }:
                from .call_trace import trace_call

                trace_call(
                    f"=== age preamble only — waiting for number: {text!r} ==="
                )
                self._schedule_caller_flush()
                return
        self._caller_buffer = ""
        await self._wait_caller_listen_window(text)
        if not _is_meaningful_caller_text(text):
            logger.info(f"Ignoring low-confidence STT fragment: {text!r}")
            return
        if self._should_drop_stt_as_echo(text):
            logger.info(f"STT echo/phantom dropped on flush: {text[:64]!r}")
            if self._telephony:
                from .call_trace import trace_call

                trace_call(f"=== STT echo dropped: {text[:80]!r} ===")
            return
        self._call.close_user_turn()
        try:
            await self._handle_caller(text)
        except Exception as exc:
            logger.exception(f"Caller flush/handle failed: {exc}")
            if self._telephony:
                from .call_trace import trace_call

                trace_call(f"=== WARNING: caller handle failed: {exc!s} ===")

    def _queue_pending_caller_text(self, text: str) -> None:
        if not _is_meaningful_caller_text(text):
            return
        cleaned = self._coerce_qualify_yes_stt(text.strip())
        if not cleaned:
            return
        if self._should_drop_stt_as_echo(cleaned):
            logger.info(f"STT echo/phantom dropped (bot speaking): {cleaned[:64]!r}")
            if self._telephony:
                from .call_trace import trace_call

                trace_call(f"=== STT echo dropped: {cleaned[:80]!r} ===")
            return
        # If the caller turn is already open, never leave speech stuck in the
        # mid-utterance queue (that caused silence, then Hello? skipping Yes).
        if self._call.can_accept_caller():
            self._buffer_caller_text(cleaned)
            self._schedule_caller_flush()
            if self._telephony:
                from .call_trace import trace_call

                trace_call(f"=== STT late-flush (turn open): {cleaned[:80]!r} ===")
            return
        # Queue each distinct utterance — do not overwrite earlier answers.
        # Exception: Whisper often rewrites "Yes." → "Yes, I have." — keep bare yes
        # so Part A / decisions advance on a real short answer.
        if self._pending_caller_texts:
            last = self._pending_caller_texts[-1]
            last_l = last.lower().rstrip(".!?")
            cleaned_l = cleaned.lower().rstrip(".!?")
            if cleaned_l in last_l or last_l in cleaned_l:
                # Only ignore real elaborations ("Yes, I have") — not duplicate bare yes
                # (those still need a single queued Yes that will flush after playback).
                if _is_bare_yes_stt(last) and _is_yes_elaboration(cleaned):
                    logger.info(
                        "STT kept bare yes — ignoring elaboration: "
                        f"{cleaned[:64]!r}"
                    )
                    if self._telephony:
                        from .call_trace import trace_call

                        trace_call(
                            f"=== STT kept bare yes (ignored elaboration "
                            f"{cleaned[:48]!r}) ==="
                        )
                    return
                if _is_bare_yes_stt(last) and _is_bare_yes_stt(cleaned):
                    # Duplicate yes while bot speaking — keep one.
                    return
                if _is_bare_yes_stt(cleaned) and _is_yes_elaboration(last):
                    # Prefer bare yes over a prior elaboration already queued.
                    self._pending_caller_texts[-1] = cleaned
                    if self._telephony:
                        from .call_trace import trace_call

                        trace_call(
                            f"=== STT replaced elaboration with bare yes: "
                            f"{cleaned[:48]!r} ==="
                        )
                    self._maybe_stop_playback_for_qualify_yes(cleaned)
                    return
                if len(cleaned) > len(last):
                    self._pending_caller_texts[-1] = cleaned
                logger.info(
                    "STT heard caller while bot speaking — queued: "
                    f"{self._pending_caller_texts[-1][:64]!r}"
                )
                return
        self._pending_caller_texts.append(cleaned)
        logger.info(
            "STT heard caller while bot speaking — queued: "
            f"{cleaned[:64]!r} ({len(self._pending_caller_texts)} waiting)"
        )
        if self._telephony:
            from .call_trace import trace_call

            trace_call(f"=== STT queued (bot speaking): {cleaned[:80]!r} ===")
            if text.strip() != cleaned:
                trace_call(
                    f"=== STT coerced qualify yes: {text.strip()[:48]!r} → {cleaned!r} ==="
                )
        self._maybe_stop_playback_for_qualify_yes(cleaned)

    def _utterance_priority(self, item: str) -> int:
        # Prefer real answers (age / yes) over "What?" / "Hello?" when several STT fragments queued.
        from .conversation import _extract_age_years, _has_qualify_negation

        if _has_qualify_negation(item):
            return 5
        if _extract_age_years(item) is not None:
            return 4
        t = item.strip().lower().rstrip(".!?")
        if _is_bare_yes_stt(t):
            return 3
        # Prefer bare yes over "Yes, I have" / "Yes, I do" elaborations.
        if _is_yes_elaboration(item):
            return 2
        if _is_consent(item):
            return 2
        if t in ("hello", "hi", "hey", "you there", "are you there"):
            return 0
        if _looks_like_question(item):
            return 1
        return 0

    def _pending_is_early_ack_only(self) -> bool:
        """True when queued STT is only yes/okay/hello — not an age answer or real question.

        On yes/no qualify (Part A, decisions), bare "yes" is the real answer — return
        False so playback does not discard it. Only age asks treat bare yes as noise.
        """
        from .conversation import State, _extract_age_years, _is_age_question

        if not self._pending_caller_texts:
            return False

        # Part A / decisions / other yes-no: keep bare yes for the FSM.
        if (
            self._engine.state == State.QUALIFY
            and self._engine._pitch_confirmed
            and self._engine._qualify_idx > 0
        ):
            current = self._engine._active_questions()[self._engine._qualify_idx - 1]
            if not _is_age_question(current):
                return False

        for item in self._pending_caller_texts:
            if _is_cant_hear(item):
                continue  # treat as noise — still play the scripted follow-up
            if _extract_age_years(item) is not None:
                return False
            t = item.strip().lower().rstrip(".!?")
            if t in (
                "yes",
                "yeah",
                "yep",
                "sure",
                "ok",
                "okay",
                "go ahead",
                "correct",
                "hello",
                "hi",
                "hey",
            ):
                continue
            if _is_consent(item):
                continue
            # "Yes, I do" / "Yes, I have" are real qualify answers — keep them.
            if _looks_like_question(item) and t not in ("hello", "hi", "hey"):
                return False
            if len(t.split()) > 2 and t not in ("are you there", "you there"):
                return False
        return True

    def _collapse_caller_queue(self) -> str | None:
        """Pick the strongest signal when the caller spoke over the bot multiple times."""
        if not self._pending_caller_texts:
            return None
        items = [t for t in self._pending_caller_texts if not _is_cant_hear(t)]
        if not items:
            # Only "can't hear you" — clear and let caller turn re-open / repeat path.
            self._pending_caller_texts.clear()
            return None
        self._pending_caller_texts.clear()
        from .conversation import _has_qualify_negation

        if any(_has_qualify_negation(x) for x in items):
            filtered = [
                x
                for x in items
                if not (
                    x.strip().lower().rstrip(".!?")
                    in ("yes", "yeah", "yep", "sure", "ok", "okay")
                    and not _has_qualify_negation(x)
                )
            ]
            if filtered:
                items = filtered
        best_idx = max(range(len(items)), key=lambda i: (self._utterance_priority(items[i]), i))
        chosen = items[best_idx]
        if len(items) > 1:
            logger.info(
                f"STT queue collapsed {len(items)} utterances — using: {chosen[:64]!r}"
            )
        return _normalize_caller_stt(chosen)

    def _move_pending_to_buffer(self) -> None:
        if not self._pending_caller_texts:
            return
        self._caller_answered_during_playback = True
        next_text = self._collapse_caller_queue()
        if not next_text:
            return
        # Never overwrite a buffered bare yes with a later elaboration fragment.
        if self._caller_buffer.strip():
            self._caller_buffer = self._merge_transcripts(self._caller_buffer, next_text)
        else:
            self._caller_buffer = next_text

    async def _handle_caller(self, text: str) -> None:
        if self._telephony:
            async with self._caller_handle_lock:
                await self._handle_caller_body(text)
            return
        await self._handle_caller_body(text)

    async def _handle_caller_body(self, text: str) -> None:
        if self._transfer_started:
            if self._telephony:
                from .call_trace import trace_call

                trace_call(f"=== STT ignored (transfer in progress): {text[:80]!r} ===")
            return
        if self._greeting_playing:
            logger.info(f"STT held during greeting playback: {text[:64]!r}")
            if self._telephony:
                from .call_trace import trace_call

                trace_call(f"=== STT held (greeting playing): {text[:80]!r} ===")
            return
        text = self._coerce_qualify_yes_stt(_normalize_caller_stt(text))
        self._caller_answered_during_playback = False
        self._call.close_user_turn()
        self._call.on_processing()
        if self._telephony_direct_media:
            asyncio.create_task(self._start_telephony_keepalive())
        else:
            await self._start_telephony_keepalive()
        logger.info(f"CALLER: {text}")
        if self._telephony:
            from .call_trace import trace_call

            trace_call(f"=== CALLER: {text[:120]!r} ===")
        self.record_caller(text)

        # Caller can't hear bot audio — repeat last line instead of KB/qualify skip.
        if self._telephony and _is_cant_hear(text):
            repeat = (self._engine._last_reply or self._followup_reply or "").strip()
            if repeat:
                from .call_trace import trace_call

                trace_call(f"=== can't-hear — repeating last bot line: {repeat[:72]!r} ===")
                self._followup_reply = self._followup_reply or None
                await self._speak_bot_text(repeat)
                return

        turn = self._engine.handle(text)
        await self._deliver_turn(turn, text)

    async def maybe_reprompt_silence(self) -> None:
        """Called every ~0.5s on phone calls: re-ask after the caller stays silent.

        Waits TELEPHONY_SILENCE_REPROMPT_S (default 7s) after the bot finishes a
        question with no caller voice, then "Are you still there? <question>".
        A second silence ends the call politely (status NA). 0 disables.
        """
        try:
            wait_s = float(os.getenv("TELEPHONY_SILENCE_REPROMPT_S", "7") or "7")
        except ValueError:
            wait_s = 7.0
        if wait_s <= 0 or not self._telephony or not self._opened:
            return
        if self._greeting_playing or self._transfer_started:
            return
        if not self._engine.waiting_for_answer() or not self._call.can_accept_caller():
            return
        if self._caller_speaking or self._pending_caller_texts or self._caller_buffer.strip():
            return
        if self._caller_handle_lock.locked():
            return
        quiet_since = max(self.last_activity_monotonic, self._caller_voice_at)
        quiet_for = time.monotonic() - quiet_since
        if quiet_for < wait_s:
            return
        async with self._caller_handle_lock:
            if not self._call.can_accept_caller() or self._caller_buffer.strip():
                return
            from .call_trace import trace_call

            trace_call(f"=== caller silent {quiet_for:.1f}s after question — re-asking ===")
            self._call.close_user_turn()
            self._call.on_processing()
            turn = self._engine.handle_silence()
            await self._deliver_turn(turn, "(silence)")

    async def _deliver_turn(self, turn: Turn, text: str) -> None:
        """Speak an FSM turn and carry out its action (transfer / hangup)."""
        if not (turn.reply or "").strip() and turn.action == Action.SPEAK:
            if self._telephony:
                from .call_trace import trace_call

                trace_call(
                    f"=== FSM held (no bot line): {text[:80]!r} ==="
                )
            self._call.finish_bot_playback()
            await self._start_telephony_keepalive(direct_silence=True)
            return
        spoken = render_speech(turn.reply)
        bot_line = " | ".join(c.text for c in spoken) or turn.reply
        logger.info(f"BOT: {bot_line}")
        if self._telephony:
            from .call_trace import trace_call

            trace_call(f"=== BOT: {bot_line[:240]!r} ===")
        followup = self._engine.take_pending_followup()
        turn, followup = self._apply_telephony_followup_policy(turn, followup)
        self._followup_reply = followup or None
        if followup:
            logger.info(f"BOT follow-up queued: {followup[:64]!r}")
        transfer_now = turn.action == Action.TRANSFER
        if transfer_now:
            self._transfer_started = True
        try:
            played = await self._speak_bot_text(turn.reply)
        except Exception as exc:
            logger.exception(f"Telephony speak failed: {exc}")
            if self._telephony:
                from .call_trace import trace_call

                trace_call(f"=== WARNING: speak failed: {exc!s} ===")
            self._call.finish_bot_playback()
            if transfer_now and not self._mic_test:
                await self._execute_transfer()
            return
        if self._telephony and (turn.reply or "").strip():
            from .call_trace import trace_call

            if played:
                trace_call(f"=== BOT (audio sent): {(turn.reply or '')[:240]!r} ===")
            else:
                trace_call(
                    f"=== WARNING: BOT text NOT played on phone: "
                    f"{(turn.reply or '')[:240]!r} ==="
                )

        if transfer_now:
            if self._mic_test:
                logger.info("MIC TEST -> qualified lead (warm transfer simulated)")
            else:
                if self._telephony:
                    # Bridge buffers ~0.5-1s of audio; redirecting earlier cuts off
                    # the end of the transfer line.
                    tail_s = float(os.getenv("TRANSFER_AFTER_SPEECH_DELAY_S", "1.2") or "1.2")
                    from .call_trace import trace_call

                    trace_call(f"=== transfer line played — transferring in {tail_s:.1f}s ===")
                    await asyncio.sleep(tail_s)
                await self._execute_transfer()
            if not self._telephony_phone_test:
                await self.push_frame(EndFrame())
        elif turn.action == Action.HANGUP:
            if self._mic_test:
                logger.info("MIC TEST -> call ended (hangup simulated)")
            else:
                await self._execute_hangup(turn.disposition or "NI")
            # Keep Telnyx media alive during phone tests so a disposition line
            # does not tear down the stream before the caller hears it.
            if not self._telephony_phone_test:
                await self.push_frame(EndFrame())

    @staticmethod
    def _transfer_extension(closer: str | None) -> str | None:
        token = (closer or "").strip()
        if not token:
            return None
        if token.startswith("+"):
            # EXTENSIONTRANSFER runs Goto(default,<ext>) — external numbers need the
            # carrier dial prefix used by the ViciDial dialplan (e.g. _9923XXXXXXXXX).
            prefix = os.getenv("VICIDIAL_TRANSFER_DIAL_PREFIX", "9").strip()
            return prefix + "".join(ch for ch in token if ch.isdigit())
        if token.isdigit():
            return token
        digits = "".join(ch for ch in token if ch.isdigit())
        return digits if len(digits) >= 3 else None

    async def _resolve_vicidial_call_id(self) -> str | None:
        call_id = (self._vicidial_call_id or "").strip() or None
        if call_id or self._vici is None:
            return call_id
        resolved = await self._vici.lookup_active_call_id(self._agent_user)
        if resolved:
            self._vicidial_call_id = resolved
            if self._telephony:
                from .call_trace import trace_call

                trace_call(f"=== ViciDial call id resolved via API: {resolved} ===")
        elif self._telephony:
            from .call_trace import trace_call

            trace_call(
                "=== WARNING: vicidial_call_id API lookup failed — "
                "check dashboard ViciDial URL/creds and API user level 7+ ==="
            )
        return self._vicidial_call_id

    async def _execute_transfer(self) -> None:
        if self._vici is None:
            logger.warning("Transfer skipped — no ViciDial client (check Integrations / .env)")
            return
        closer = (self._engine.script.transfer_closer_user or "").strip()
        preset = (
            (self._engine.script.transfer_preset or "").strip()
            or self._transfer_preset
            or settings.vicidial_transfer_preset
        )

        if self._telephony:
            from .call_trace import trace_call

            trace_call(f"=== TRANSFER closer={closer or '-'} preset={preset or '-'} ===")
        call_id = await self._resolve_vicidial_call_id()
        if call_id:
            extension = self._transfer_extension(closer)
            if extension and extension == (self._agent_user or "").strip():
                # Extension = bot's own remote-agent seat → call re-enters AudioSocket
                # and the caller hears the greeting again.
                if self._telephony:
                    from .call_trace import trace_call

                    trace_call(
                        f"=== WARNING: closer {closer!r} is this bot's own extension — "
                        "using in-group transfer instead (set a real closer in the campaign) ==="
                    )
                extension = None
            if extension:
                logger.info(
                    f"FSM -> remote-agent EXTENSIONTRANSFER ext={extension} "
                    f"call_id={call_id}"
                )
                if self._telephony:
                    from .call_trace import trace_call

                    trace_call(
                        f"=== INGROUPTRANSFER skipped (using EXTENSIONTRANSFER "
                        f"ext={extension} call_id={call_id}) ==="
                    )
                result = await self._vici.remote_agent_transfer(
                    self._agent_user,
                    call_id,
                    extension=extension,
                    status="XFER",
                )
            else:
                ingroup = preset or "DEFAULTINGROUP"
                logger.info(
                    f"FSM -> remote-agent INGROUPTRANSFER ingroup={ingroup} "
                    f"call_id={call_id}"
                )
                if self._telephony:
                    from .call_trace import trace_call

                    trace_call(
                        f"=== INGROUPTRANSFER ingroup={ingroup} "
                        f"call_id={call_id} ==="
                    )
                result = await self._vici.remote_agent_transfer(
                    self._agent_user,
                    call_id,
                    ingroup=ingroup,
                    status="XFER",
                )
            if not ViciDialClient.api_succeeded(result):
                logger.error(f"Remote-agent transfer failed: {result[:200]}")
            return

        if self._telephony:
            from .call_trace import trace_call

            trace_call(
                "=== WARNING: transfer with no vicidial_call_id — "
                "trying agent-seat warm_transfer (often fails for remote agent) ==="
            )
        if closer:
            logger.info(f"FSM -> warm transfer to closer {closer}")
            result = await self._vici.warm_transfer(self._agent_user, closer_user=closer)
        else:
            logger.info(f"FSM -> warm transfer (preset={preset})")
            result = await self._vici.warm_transfer(self._agent_user, preset=preset)
        await self._vici.set_disposition(self._agent_user, "XFER")
        if not ViciDialClient.api_succeeded(result):
            logger.error(f"Warm transfer failed: {result[:200]}")
            if self._telephony:
                from .call_trace import trace_call

                trace_call(f"=== WARNING: warm transfer failed: {result[:160]} ===")

    async def _execute_hangup(self, status: str = "NI") -> None:
        if self._vici is None:
            logger.warning("Hangup skipped — no ViciDial client")
            return
        if self._vicidial_call_id:
            logger.info(
                f"FSM -> remote-agent HANGUP call_id={self._vicidial_call_id} status={status}"
            )
            result = await self._vici.remote_agent_hangup(
                self._agent_user, self._vicidial_call_id, status=status
            )
            if not ViciDialClient.api_succeeded(result):
                logger.error(f"Remote-agent hangup failed: {result[:200]}")
            return
        logger.info(f"FSM -> disposition {status} + hangup")
        await self._vici.set_disposition(self._agent_user, status)
        await self._vici.hangup(self._agent_user)

    async def process_frame(self, frame, direction):  # type: ignore[override]
        await super().process_frame(frame, direction)

        # Mic audio must not reach TTS — only STT/VAD consume it upstream.
        if isinstance(frame, (InputAudioRawFrame, AudioRawFrame)):
            return

        # Track caller voice so the silence reprompt never talks over them.
        name = type(frame).__name__
        if name == "VADUserStartedSpeakingFrame":
            self._caller_speaking = True
            self._caller_voice_at = time.monotonic()
        elif name in ("VADUserStoppedSpeakingFrame", "InterimTranscriptionFrame", "TranscriptionFrame"):
            if name == "VADUserStoppedSpeakingFrame":
                self._caller_speaking = False
                if self._telephony:
                    from .call_trace import trace_call

                    # Marks the real end of the caller's speech (call_timing.py measures from here).
                    trace_call("=== caller stopped speaking ===")
            self._caller_voice_at = time.monotonic()

        if isinstance(frame, StartFrame):
            # ViciDial plays greeting via direct bulk PCM — pipeline TTS here overlaps
            # with that path and callers hear greeting + pitch at once.
            if self._telephony and self._telephony_direct_media:
                # Do not clobber SPEAKING while greeting PCM is on the wire.
                if not self._greeting_playing and self._call.state == CallState.IDLE:
                    self._call.on_listening()
                await self.push_frame(frame, direction)
                return
            if not self._opened:
                self._opened = True
                self._call.state = CallState.LISTENING
                opening = self._engine.open()
                spoken = render_speech(opening.reply)
                logger.info(f"BOT: {' | '.join(c.text for c in spoken) or opening.reply}")
                self.record_bot(opening.reply)
                await self.push_frame(TTSSpeakFrame(opening.reply))
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, InterruptionFrame):
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, InterimTranscriptionFrame):
            return

        if isinstance(frame, BotStoppedSpeakingFrame):
            # Scripted follow-up (Part A/B after pitch body) beats early yes/hello so the
            # caller hears the question; their queued Yes answers it on the next BSSF.
            if (
                self._followup_reply
                and self._pending_caller_texts
                and self._pending_is_early_ack_only()
            ):
                logger.info(
                    "Keeping bot follow-up — queued STT is early ack only "
                    f"({len(self._pending_caller_texts)} waiting)"
                )
            elif self._pending_caller_texts:
                if self._followup_reply:
                    logger.info(
                        "Dropping bot follow-up — caller has queued speech waiting"
                    )
                    self._followup_reply = None
                if not self._call.can_accept_caller():
                    self._call.finish_bot_playback()
                await self._start_telephony_keepalive()
                logger.info("Bot playback done — releasing queued caller audio")
                self._move_pending_to_buffer()
                if self._caller_buffer:
                    self._schedule_caller_flush()
                await self.push_frame(frame, direction)
                return
            if self._followup_reply:
                if self._telephony_direct_media:
                    logger.info(
                        "Dropping auto follow-up on telephony direct — "
                        f"listening for caller: {self._followup_reply[:64]!r}"
                    )
                    self._followup_reply = None
                else:
                    followup = self._followup_reply
                    self._followup_reply = None
                    spoken = render_speech(followup)
                    logger.info(
                        f"BOT follow-up: {' | '.join(c.text for c in spoken) or followup}"
                    )
                    self._call.on_processing()
                    await self._speak_bot_text(followup)
                    await self.push_frame(frame, direction)
                    return
            if not self._call.can_accept_caller():
                self._call.finish_bot_playback()
            if self._call.can_accept_caller():
                if self._pending_caller_texts or self._caller_buffer.strip():
                    await self._start_telephony_keepalive()
                self._move_pending_to_buffer()
                if self._caller_buffer:
                    self._schedule_caller_flush()
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, VADUserStoppedSpeakingFrame):
            if self._pending_caller_texts and self._call.can_accept_caller():
                self._move_pending_to_buffer()
            if self._call.can_accept_caller() and self._caller_buffer:
                # Debounce so "I'm" + "82 years old" arrive as one flush (not instant VAD cut).
                self._schedule_caller_flush()
            elif self._caller_buffer:
                self._schedule_caller_flush()
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, (EndFrame, SystemFrame)):
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, TranscriptionFrame) and frame.text:
            text = frame.text.strip()
            if not text:
                return

            if not self._call.can_accept_caller():
                if self._call.state in (CallState.SPEAKING, CallState.PROCESSING):
                    if self._maybe_barge_in_for_caller(text):
                        await self._interrupt_and_handle_caller(text, direction)
                        return
                    self._queue_pending_caller_text(text)
                elif self._pending_caller_texts:
                    self._queue_pending_caller_text(text)
                else:
                    logger.info(
                        f"STT held (turn closed, state={self._call.state.value}): "
                        f"{text[:64]!r}"
                    )
                    if self._telephony:
                        from .call_trace import trace_call

                        trace_call(
                            f"=== STT held (state={self._call.state.value}): "
                            f"{text[:80]!r} ==="
                        )
                return

            if not _is_meaningful_caller_text(text):
                return

            if self._should_drop_stt_as_echo(text):
                logger.info(f"STT echo/phantom dropped: {text[:64]!r}")
                if self._telephony:
                    from .call_trace import trace_call

                    trace_call(f"=== STT echo dropped: {text[:80]!r} ===")
                return

            # Drain mid-bot STT before accepting new audio — prefer Yes over Hello?.
            if self._pending_caller_texts:
                self._pending_caller_texts.append(text.strip())
                merged = self._collapse_caller_queue()
                if merged:
                    self._caller_buffer = merged
                    logger.info(f"STT merged with mid-bot queue: {merged[:64]!r}")
                    if self._telephony:
                        from .call_trace import trace_call

                        trace_call(f"=== STT merged pending: {merged[:80]!r} ===")
                    self._schedule_caller_flush()
                return

            self._buffer_caller_text(text)
            logger.info(f"STT buffered caller text: {text[:64]!r}")
            if self._telephony:
                from .call_trace import trace_call

                trace_call(f"=== STT buffered: {text[:80]!r} ===")
            self._schedule_caller_flush()
            return

        await self.push_frame(frame, direction)


def _speech_settings(*, telephony: bool = False) -> tuple[int, int, int]:
    if telephony:
        return (
            settings.telephony_speech_max_words,
            settings.telephony_pause_min_ms,
            settings.telephony_pause_max_ms,
        )
    return (
        settings.speech_max_words,
        settings.speech_pause_min_ms,
        settings.speech_pause_max_ms,
    )


def _script_cache_lines(script: ScriptConfig, *, telephony: bool = False) -> list[str]:
    max_words, pause_min, pause_max = _speech_settings(telephony=telephony)
    if telephony:
        # Must match SpeechRendererNode (telephony_utterance_max_words), not speech_max_words.
        max_words = settings.telephony_utterance_max_words
    engine = ConversationEngine(script=script)
    consent_q = engine._pitch_consent_question()
    # Live `_deliver_pitch` speaks statement + Part A/B in one turn.
    pitch_body, pitch_embedded = engine._pitch_statement_and_first_question()
    from .conversation import _ensure_part_a_first, _looks_like_medicare_script, _PART_A_QUESTION

    medicare = _looks_like_medicare_script(script)
    questions = _ensure_part_a_first(list(script.qualifying_questions), medicare=medicare)
    if pitch_embedded and not questions:
        questions = [pitch_embedded]
    joined_pitch = pitch_body
    if questions:
        first = questions[0]
        if not first.endswith("?"):
            first = f"{first}?"
        if first.lower() not in (pitch_body or "").lower():
            joined_pitch = f"{(pitch_body or '').rstrip(' .!?')}. {first}".strip()

    lines = [
        script.greeting,
        script.pitch,
        joined_pitch,
        pitch_body,
        engine._consent_prompt(),
        engine._short_prompt,
        *questions,
        _PART_A_QUESTION,
        *script.qualifying_questions,
        "Sorry — what age are you?",
        "Sorry — could you say yes or no?",
    ]
    # Pitch is spoken as body + consent follow-up — warm both so first reply isn't silent.
    if consent_q and "?" in (script.pitch or ""):
        pitch = prepare_for_speech(script.pitch)
        pos = pitch.lower().rfind(consent_q.strip().lower())
        if pos >= 0:
            body = pitch[:pos].strip().rstrip(".—-,; ")
            if body:
                lines.append(body)
        lines.append(consent_q if consent_q.endswith("?") else f"{consent_q}?")
    lines.extend([script.transfer_line, script.not_interested_line, script.dnc_line])
    lines.append(script.disqualified_line)
    # Yes/no age fallbacks ("Are you 65 or older?" — threshold from the question's rule).
    age_fallbacks = [
        engine._age_fallback_question(q) for q in questions if engine._is_age_like(q)
    ]
    for q in questions:
        if engine._is_age_like(q):
            lines.extend([engine._age_fallback_question(q), engine._age_fallback_retry(q)])
        rule = script.rule_for(q)
        if rule is not None and rule.is_open:
            lines.append(engine.didnt_catch_line(q))
    if telephony:
        # Silence reprompts ("Are you still there? <question>") and the no-answer exit.
        from .conversation import _STILL_THERE

        reprompt_qs = [*questions, consent_q, *age_fallbacks]
        for q in reprompt_qs:
            q = (q or "").strip()
            if q:
                lines.append(f"{_STILL_THERE} {q if q.endswith('?') else q + '?'}")
        lines.append(script.no_answer_line)
    for entry in script.knowledge_base:
        answer = prepare_for_speech(entry.answer)
        if not answer:
            continue
        lines.append(answer)
        if telephony:
            lines.append(f"{answer} {consent_q}")
            lines.append(f"{answer} {engine._short_prompt}")
            for question in questions:
                lines.append(f"{answer} {question}")
    if telephony:
        lines.append(TELEPHONY_KB_MISS_REPLY)
        lines.append(FALLBACK_REPLY)
        for fallback in (
            "Sorry — could you say yes or no?",
            "Sorry, could you repeat that?",
            engine._short_prompt,
            (
                "I totally get that — it's just a quick eligibility check. "
                "Takes about thirty seconds, fair enough?"
            ),
        ):
            spoken = prepare_for_speech(fallback)
            if spoken:
                lines.append(spoken)
    raw = [line.strip() for line in lines if line and line.strip()]
    return iter_chunk_texts(
        raw,
        telephony=telephony,
        max_words=max_words,
        pause_min_ms=pause_min,
        pause_max_ms=pause_max,
    )


def _is_chatterbox_backend() -> bool:
    return settings.voice_backend == "chatterbox"


def _is_piper_backend() -> bool:
    return settings.voice_backend == "gpu"


def _inference_pool_enabled() -> bool:
    from .inference_client import inference_pool_enabled

    return inference_pool_enabled()


def _is_local_gpu_backend() -> bool:
    return _is_chatterbox_backend() or _is_piper_backend()


def _require_api_keys() -> None:
    missing = []
    if not settings.google_api_key:
        missing.append("GOOGLE_API_KEY")
    if _is_local_gpu_backend():
        if _is_chatterbox_backend():
            try:
                from .chatterbox_paths import resolve_chatterbox_reference

                resolve_chatterbox_reference(settings.chatterbox_reference_audio or None)
            except FileNotFoundError as exc:
                raise RuntimeError(str(exc)) from exc
        elif _is_piper_backend():
            try:
                from .piper_paths import resolve_piper_exe, resolve_piper_model

                resolve_piper_exe(settings.piper_exe or None)
                resolve_piper_model(settings.piper_model or None)
            except FileNotFoundError as exc:
                raise RuntimeError(str(exc)) from exc
    else:
        if not settings.deepgram_api_key:
            missing.append("DEEPGRAM_API_KEY")
        if not settings.fish_api_key:
            missing.append("FISH_AUDIO_API_KEY")
    if missing:
        raise RuntimeError(
            "Missing API keys for live mode: "
            + ", ".join(missing)
            + ". Add them to dashboard/.env.local or agent/.env.local."
        )


def _telephony_vad_params() -> VADParams:
    """PSTN audio is quieter and noisier than a laptop mic — relax Silero thresholds."""
    stop = max(0.22, min(0.65, settings.telephony_vad_stop_secs))
    return VADParams(
        confidence=0.35,
        start_secs=0.13,
        stop_secs=stop,
        # 0.25 was too high for AudioSocket/ulaw — VAD never fired, so no STT/CALLER.
        min_volume=0.08,
    )


def _build_vad(*, telephony: bool = False) -> VADProcessor:
    params = _telephony_vad_params() if telephony else VADParams(stop_secs=0.5)
    return VADProcessor(
        vad_analyzer=SileroVADAnalyzer(params=params),
        audio_idle_timeout=2.0 if telephony else 1.0,
    )


def _build_stt(*, telephony: bool = False):
    if _is_local_gpu_backend():
        no_speech_prob = 0.5 if telephony else 0.4
        if _inference_pool_enabled():
            from .pooled_stt import PooledWhisperSTTService

            return PooledWhisperSTTService(
                no_speech_prob=no_speech_prob,
                telephony=telephony,
            )

        from pipecat.services.whisper.stt import WhisperSTTService
        from pipecat.transcriptions.language import Language

        from .shared_whisper_stt import SharedModelWhisperSTTService

        logger.info(
            f"STT: faster-whisper ({settings.whisper_model}, "
            f"device={settings.whisper_device}, compute={settings.whisper_compute_type}, "
            f"telephony={telephony}, no_speech_prob={no_speech_prob})"
        )
        stt_cls = SharedModelWhisperSTTService if telephony else WhisperSTTService
        return stt_cls(
            device=settings.whisper_device,
            compute_type=settings.whisper_compute_type,
            settings=WhisperSTTService.Settings(
                model=settings.whisper_model,
                language=Language.EN,
                no_speech_prob=no_speech_prob,
            ),
        )

    logger.info("STT: Deepgram Nova-3")
    return DeepgramSTTService(
        api_key=settings.deepgram_api_key,
        audio_passthrough=False,
    )


def _seed_pooled_greeting_cache(
    svc: object,
    *,
    script: ScriptConfig,
    sample_rate: int,
) -> None:
    """Ensure opening greeting PCM is on the worker for instant play / greeting kick."""
    from .chatterbox_tts import TELEPHONY_PIPELINE_RATE
    from .speech_renderer import prepare_for_speech, render_speech_telephony

    cache = getattr(svc, "_cache", None)
    if not isinstance(cache, dict):
        return
    try:
        from .inference_client import get_inference_client

        client = get_inference_client()
        telephony = sample_rate == TELEPHONY_PIPELINE_RATE
        greeting = prepare_for_speech(script.greeting)
        if not greeting.strip():
            return
        chunks = render_speech_telephony(
            greeting, max_words=settings.telephony_utterance_max_words
        )
        for chunk in chunks:
            line = chunk.text.strip()
            if not line or line in cache:
                continue
            voice = getattr(svc, "_voice", None)
            cache[line] = client.synthesize_sync(
                line,
                **({"voice": voice} if voice else {}),
                sample_rate=sample_rate,
                telephony=telephony,
            )
        if cache:
            logger.info(f"Pooled greeting seeded: {len(chunks)} chunk(s) in worker cache")
    except Exception as exc:
        logger.warning(f"Pooled greeting seed failed (live synth on call): {exc}")


def _load_audio_library(
    lines: list[str],
    *,
    org_id: str | None,
    sample_rate: int,
    telephony: bool,
    reference,
):
    """Pre-recorded clips for ``lines`` from the v2 audio library (never fails startup)."""
    try:
        from .audio_library import library_for

        library = library_for(
            org_id=org_id,
            sample_rate=sample_rate,
            telephony=telephony,
            reference_path=reference,
        )
        if library is None:
            return {}, None
        return library.load(lines).cache, library
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Audio library unavailable (recording on GPU instead): {exc}")
        return {}, None


def _save_to_audio_library(library, recorded: dict[str, bytes]) -> None:
    """Write lines recorded at startup back to the library so the next bot skips the GPU."""
    if library is None or not recorded:
        return
    saved = 0
    for text, pcm in recorded.items():
        try:
            if library.save(text, pcm):
                saved += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Audio library: could not save {text[:40]!r}: {exc}")
    if saved:
        logger.info(f"Audio library: saved {saved} new line(s)")


def _voice_reference(script: ScriptConfig):
    """Campaign voice WAV (dashboard → campaign → Voice); GPU default if unset."""
    if not _is_chatterbox_backend():
        return None
    from .voices import reference_for_script

    return reference_for_script(script)


def _tts_cache_key(sample_rate: int, telephony: bool, reference) -> tuple:
    return (sample_rate, telephony, str(reference) if reference else "")


def _build_tts(
    *,
    script: ScriptConfig,
    sample_rate: int,
    telephony: bool = False,
    org_id: str | None = None,
    reference=None,
):
    if _is_chatterbox_backend():
        from .chatterbox_paths import resolve_chatterbox_device, resolve_chatterbox_reference
        from .chatterbox_tts import ChatterboxTTSService, TELEPHONY_PIPELINE_RATE, warm_chatterbox_cache_sync

        telephony = telephony or sample_rate == TELEPHONY_PIPELINE_RATE
        default_ref = resolve_chatterbox_reference(settings.chatterbox_reference_audio or None)
        reference = reference or default_ref
        # The pool only needs a voice when it isn't its own default.
        pool_voice = None if str(reference) == str(default_ref) else str(reference)
        if _inference_pool_enabled():
            from .inference_client import get_inference_client
            from .pooled_tts import PooledChatterboxTTSService

            client = get_inference_client()
            try:
                warm = client.warm_cache_sync(
                    texts=_script_cache_lines(script, telephony=telephony),
                    sample_rate=sample_rate,
                    telephony=telephony,
                    org_id=org_id,
                    **({"voice": pool_voice} if pool_voice else {}),
                )
                logger.info(
                    f"Pooled TTS cache warmed: {warm.get('cache_size', 0)} line(s) "
                    f"({warm.get('from_library', 0)} from audio library, "
                    f"{warm.get('warmed', 0)} recorded) via {client._base}"
                )
            except Exception as exc:
                logger.warning(f"Pooled cache warm failed (live synthesis only): {exc}")
            svc = PooledChatterboxTTSService(sample_rate=sample_rate, voice=pool_voice)
            _seed_pooled_greeting_cache(svc, script=script, sample_rate=sample_rate)
            if pool_voice:
                logger.info(f"TTS voice: {reference.name} (campaign voice)")
            return svc

        device = resolve_chatterbox_device(
            settings.chatterbox_device or settings.whisper_device or None
        )
        logger.info(
            f"TTS: Chatterbox Turbo (device={device}, ref={reference.name}, telephony={telephony})"
        )
        lines = _script_cache_lines(script, telephony=telephony)
        cache, library = _load_audio_library(
            lines,
            org_id=org_id,
            sample_rate=sample_rate,
            telephony=telephony,
            reference=reference,
        )
        missing = [line for line in lines if line.strip() and line.strip() not in cache]
        if missing:
            try:
                recorded = warm_chatterbox_cache_sync(
                    texts=missing,
                    reference_path=reference,
                    device=device,
                    exaggeration=settings.chatterbox_exaggeration,
                    cfg_weight=settings.chatterbox_cfg_weight,
                    sample_rate=sample_rate,
                    telephony=telephony,
                )
            except Exception as exc:
                logger.warning(f"Chatterbox cache warm failed (live synthesis only): {exc}")
                recorded = {}
            cache.update(recorded)
            _save_to_audio_library(library, recorded)
        logger.info(
            f"Chatterbox script lines ready: {len(cache)} "
            f"({len(cache) - len(missing)} from audio library)"
        )
        return ChatterboxTTSService(
            reference_audio=str(reference),
            device=device,
            exaggeration=settings.chatterbox_exaggeration,
            cfg_weight=settings.chatterbox_cfg_weight,
            sample_rate=sample_rate,
            cache=cache,
        )

    if _is_piper_backend():
        from .piper_tts import PiperTTSService, warm_piper_cache_sync

        logger.info("TTS: Piper (local)")
        cache = warm_piper_cache_sync(
            texts=_script_cache_lines(script, telephony=telephony),
            piper_exe=settings.piper_exe or None,
            model_path=settings.piper_model or None,
            speaker=settings.piper_speaker,
            sample_rate=sample_rate,
        )
        logger.info(f"Piper cache warmed: {len(cache)} script line(s)")
        return PiperTTSService(
            piper_exe=settings.piper_exe or None,
            model_path=settings.piper_model or None,
            speaker=settings.piper_speaker,
            sample_rate=sample_rate,
            cache=cache,
        )

    logger.info("TTS: Fish Audio")
    return FishAudioTTSService(
        api_key=settings.fish_api_key,
        model=settings.fish_model,
        reference_id=settings.fish_reference_id,
        sample_rate=sample_rate,
    )


_cached_stt = None
_cached_tts: dict[tuple, object] = {}
_voices_preparing: set[tuple] = set()
_voices_lock = threading.Lock()


def _prepare_voice_in_background(key: tuple, *, script: ScriptConfig, sample_rate: int, org_id, reference) -> None:
    with _voices_lock:
        if key in _voices_preparing or key in _cached_tts:
            return
        _voices_preparing.add(key)
    logger.info(f"Voice {getattr(reference, 'name', reference)} not ready — preparing in background")

    def _run() -> None:
        try:
            _cached_tts[key] = _build_tts(
                script=script, sample_rate=sample_rate, telephony=True, org_id=org_id, reference=reference
            )
            logger.info(f"Voice {getattr(reference, 'name', reference)} ready for the next call")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Background voice prep failed: {exc}")
        finally:
            with _voices_lock:
                _voices_preparing.discard(key)

    threading.Thread(target=_run, name="voice-prep", daemon=True).start()


def prewarm_voice_stack(
    script: ScriptConfig | None = None,
    *,
    sample_rate: int = 16000,
    telephony: bool = False,
    org_id: str | None = None,
) -> None:
    """Load STT/TTS weights before the first live call (avoids blocking on connect)."""
    global _cached_stt, _cached_tts
    _require_api_keys()
    script = script or ScriptConfig.load()
    from .chatterbox_tts import TELEPHONY_PIPELINE_RATE

    if sample_rate == TELEPHONY_PIPELINE_RATE:
        telephony = True
    logger.info(
        f"Pre-warming voice stack (sample_rate={sample_rate}, telephony={telephony})..."
    )
    if _inference_pool_enabled():
        from .inference_client import get_inference_client

        client = get_inference_client()
        client.wait_until_ready()
        if _is_local_gpu_backend():
            _cached_stt = _build_stt(telephony=telephony)
        if _is_chatterbox_backend():
            reference = _voice_reference(script)
            _cached_tts[_tts_cache_key(sample_rate, telephony, reference)] = _build_tts(
                script=script,
                sample_rate=sample_rate,
                telephony=telephony,
                org_id=org_id,
                reference=reference,
            )
        logger.info("Voice stack pre-warm complete (inference pool mode).")
        return

    _cached_stt = _build_stt(telephony=telephony)
    reference = _voice_reference(script)
    _cached_tts[_tts_cache_key(sample_rate, telephony, reference)] = _build_tts(
        script=script, sample_rate=sample_rate, telephony=telephony, org_id=org_id, reference=reference
    )
    logger.info("Voice stack pre-warm complete.")




def tts_processor_for_cleanup(pipeline) -> object | None:
    """Chatterbox TTS for cancel_background_work (not bulk-media/output processors)."""
    from .chatterbox_tts import ChatterboxTTSService
    from .pooled_tts import PooledChatterboxTTSService

    for proc in pipeline.processors:
        if isinstance(proc, (ChatterboxTTSService, PooledChatterboxTTSService)):
            return proc
    return None


def build_pipeline(
    transport,
    *,
    agent_user: str = "MIC-TEST",
    script: ScriptConfig | None = None,
    mic_test: bool = False,
    sample_rate: int = 16000,
    telephony: bool = False,
    vicidial_client: ViciDialClient | None = None,
    vicidial_call_id: str | None = None,
    transfer_preset: str | None = None,
    on_call_should_end: Callable[[str], Awaitable[None]] | None = None,
    is_call_active: Callable[[], bool] | None = None,
    telnyx_send_json: Callable[[str], Awaitable[None]] | None = None,
    org_id: str | None = None,
) -> Pipeline:
    """Assemble the live pipeline. `transport` provides audio in/out frames."""
    global _cached_stt

    if not PIPECAT_AVAILABLE:
        extra = "whisper" if _is_local_gpu_backend() else "deepgram"
        raise RuntimeError(
            f'Pipecat is not installed. Run: pip install "pipecat-ai[{extra},local,silero]" pyaudio'
        )

    _require_api_keys()

    from .chatterbox_tts import TELEPHONY_PIPELINE_RATE

    if sample_rate == TELEPHONY_PIPELINE_RATE:
        telephony = True

    script = script or ScriptConfig.load()
    if _is_chatterbox_backend():
        backend = "Chatterbox (Whisper + Chatterbox Turbo)"
    elif _is_piper_backend():
        backend = "GPU (Whisper + Piper)"
    else:
        backend = "managed (Deepgram + Fish)"
    mode = "telephony" if telephony else "local"
    logger.info(f"Voice backend: {backend} ({mode}, {sample_rate} Hz)")

    # Telephony: fresh STT processor each call (shared model weights). Reusing one
    # WhisperSTTService blocks StartFrame on call #2 when the prior call ended
    # during transcription.
    if telephony:
        stt = _build_stt(telephony=True)
        logger.info("STT: fresh Whisper processor for telephony (shared model weights)")
    else:
        stt = _cached_stt or _build_stt(telephony=False)
    # Campaign voice can change between calls (dashboard → campaign → Voice);
    # each voice gets its own warm TTS, built once and reused.
    reference = _voice_reference(script)
    tts_key = _tts_cache_key(sample_rate, telephony, reference)
    tts_base = _cached_tts.get(tts_key)
    if tts_base is None and telephony:
        fallback = next(
            (t for k, t in _cached_tts.items() if k[0] == sample_rate and k[1] == telephony),
            None,
        )
        if fallback is not None:
            # New voice not ready: record its lines in the background and keep this
            # caller on the current voice instead of making them wait in silence.
            _prepare_voice_in_background(
                tts_key, script=script, sample_rate=sample_rate, org_id=org_id, reference=reference
            )
            tts_base = fallback
    if tts_base is None:
        tts_base = _build_tts(
            script=script,
            sample_rate=sample_rate,
            telephony=telephony,
            org_id=org_id,
            reference=reference,
        )
        _cached_tts[tts_key] = tts_base
    # Each call gets its own TTS instance (shared warm cache) so GPU locks from a
    # prior call cannot block StartFrame on a Telnyx reconnect.
    if telephony and hasattr(tts_base, "clone_with_shared_cache"):
        tts = tts_base.clone_with_shared_cache()
    else:
        tts = tts_base
    vad = _build_vad(telephony=telephony)

    from .gemini import check_answer_condition, interpret_enabled, interpret_qualify_answer

    engine = ConversationEngine(
        script=script,
        answer_offscript=lambda q, ctx: answer_offscript(
            q, ctx, script.knowledge_base, telephony=telephony
        ),
        interpret_answer=interpret_qualify_answer if interpret_enabled() else None,
        check_condition=check_answer_condition if interpret_enabled() else None,
    )
    call_controller = CallController()
    vici = None if mic_test else (vicidial_client or ViciDialClient())
    fronter = FronterProcessor(
        engine,
        vici,
        agent_user,
        mic_test=mic_test,
        call_controller=call_controller,
        telephony=telephony,
        telephony_phone_test=telephony and mic_test,
        vicidial_call_id=vicidial_call_id,
        transfer_preset=transfer_preset,
        on_call_should_end=on_call_should_end,
        is_call_active=is_call_active,
    )
    barge_in = BargeInProcessor(call_controller, telephony=telephony)
    max_words, pause_min, pause_max = _speech_settings(telephony=telephony)
    speech_renderer = SpeechRendererNode(
        call_controller,
        max_words=max_words,
        pause_min_ms=pause_min,
        pause_max_ms=pause_max,
        telephony=telephony and settings.telephony_single_utterance,
        telephony_max_words=settings.telephony_utterance_max_words,
    )

    processors = [
        transport.input(),
        vad,
        barge_in,
        stt,
        fronter,
        speech_renderer,
        tts,
    ]
    if telephony:
        from .telnyx_media import TelnyxBulkMediaProcessor, telephony_bulk_media_enabled

        if telephony_bulk_media_enabled():
            send_json = telnyx_send_json
            if send_json is None:
                ws_client = getattr(transport, "_client", None) or getattr(
                    transport, "_websocket", None
                )
                if ws_client is not None:

                    async def send_json(payload: str) -> None:  # type: ignore[misc]
                        if hasattr(ws_client, "send_text"):
                            await ws_client.send_text(payload)
                        else:
                            await ws_client.send(payload)

            if send_json is not None:
                encoding = os.getenv("TELNYX_STREAM_CODEC", "PCMU")
                processors.append(
                    TelnyxBulkMediaProcessor(send_json=send_json, encoding=encoding)
                )
                logger.info(f"Telnyx bulk media enabled (encoding={encoding})")
            else:
                logger.warning(
                    "Telnyx bulk media skipped — pass telnyx_send_json or fix transport WS"
                )
    processors.append(transport.output())

    return Pipeline(processors)


def cached_telephony_tts(script: ScriptConfig | None = None) -> object | None:
    """Warm telephony TTS for this script's voice (any telephony TTS if unknown)."""
    from .chatterbox_tts import TELEPHONY_PIPELINE_RATE

    if script is not None:
        try:
            key = _tts_cache_key(TELEPHONY_PIPELINE_RATE, True, _voice_reference(script))
            if key in _cached_tts:
                return _cached_tts[key]
        except Exception:  # noqa: BLE001
            pass
    for key, tts in _cached_tts.items():
        if key[0] == TELEPHONY_PIPELINE_RATE and key[1]:
            return tts
    return None
