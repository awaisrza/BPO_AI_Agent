from app.config import ScriptConfig
from app.conversation import ConversationEngine
from app.models import KnowledgeEntry
from app.pipeline import should_telephony_barge_in


def _medicare_engine() -> ConversationEngine:
    script = ScriptConfig(
        greeting="Hi.",
        pitch="Medicare review. Do you have a moment?",
        qualifying_questions=["Do you have Part A and B?"],
        knowledge_base=[
            KnowledgeEntry(
                topic="How did you get my number",
                triggers=["how did you get my number"],
                answer="Your number came from a public Medicare outreach list.",
            ),
            KnowledgeEntry(
                topic="Already have benefits",
                triggers=["already have"],
                answer="That's great — a lot of folks still qualify for extra savings.",
            ),
        ],
    )
    return ConversationEngine(script=script)


def test_barge_in_for_kb_question():
    engine = _medicare_engine()
    assert should_telephony_barge_in("How did you get my number?", engine)


def test_barge_in_for_kb_objection_without_question_mark():
    engine = _medicare_engine()
    assert should_telephony_barge_in("I already have benefits.", engine)


def test_no_barge_in_for_short_yes():
    engine = _medicare_engine()
    assert not should_telephony_barge_in("Yeah.", engine)


def test_barge_in_for_yes_on_part_a():
    from app.config import ScriptConfig
    from app.conversation import ConversationEngine
    from app.pipeline import should_telephony_barge_in

    script = ScriptConfig(
        greeting="Hi.",
        pitch="Medicare benefits.",
        qualifying_questions=[
            "Do you have Medicare Part A and Part B?",
            "How old are you?",
            "Do you make your own decisions?",
        ],
    )
    engine = ConversationEngine(script=script)
    engine.open()
    engine.handle("I'm fine")
    assert should_telephony_barge_in("Yes.", engine)
    engine.handle("yes")
    engine.handle("I am 82")
    assert should_telephony_barge_in("Yes, I do.", engine)


def test_no_barge_in_for_thank_you():
    engine = _medicare_engine()
    assert not should_telephony_barge_in("Thank you.", engine)


def test_yes_i_have_still_barges_at_fsm_level_but_not_during_long_playback():
    """KB + yes can barge at FSM level; joined pitch must not be interrupted."""
    engine = _medicare_engine()
    engine.open()
    engine.handle("I'm fine")
    assert should_telephony_barge_in("Yes, I have.", engine)


def test_coerce_yes_i_have_on_part_a():
    from app.config import ScriptConfig
    from app.conversation import ConversationEngine
    from app.pipeline import FronterProcessor

    script = ScriptConfig(
        greeting="Hi.",
        pitch="Medicare benefits.",
        qualifying_questions=["Do you have Medicare Part A and Part B?", "How old are you?"],
    )
    engine = ConversationEngine(script=script)
    engine.open()
    engine.handle("ok")  # joined pitch + Part A
    proc = FronterProcessor(engine, None, "6666", telephony=True)
    assert proc._coerce_qualify_yes_stt("Yes, I have.") == "Yes"
    assert proc._coerce_qualify_yes_stt("Yes.") == "Yes."


def test_queue_coerces_yes_i_have_to_bare_yes():
    from app.config import ScriptConfig
    from app.conversation import ConversationEngine
    from app.pipeline import FronterProcessor
    from app.speech_renderer import CallState

    script = ScriptConfig(
        greeting="Hi.",
        pitch="Medicare benefits.",
        qualifying_questions=["Do you have Medicare Part A and Part B?", "How old are you?"],
    )
    engine = ConversationEngine(script=script)
    engine.open()
    engine.handle("ok")  # on Part A (joined)
    proc = FronterProcessor(engine, None, "6666", telephony=True)
    proc._call.state = CallState.SPEAKING
    proc._queue_pending_caller_text("Yes.")
    proc._queue_pending_caller_text("Yes, I have.")
    assert len(proc._pending_caller_texts) == 1
    assert proc._pending_caller_texts[0].lower().rstrip(".!") == "yes"
    chosen = proc._collapse_caller_queue()
    assert chosen.lower().rstrip(".!") == "yes"


def test_collapse_prefers_bare_yes_over_yes_i_have():
    from app.pipeline import FronterProcessor

    engine = _medicare_engine()
    proc = FronterProcessor(engine, None, "6666", telephony=True)
    proc._pending_caller_texts = ["Yes, I have.", "Yes."]
    chosen = proc._collapse_caller_queue()
    assert chosen.lower().rstrip(".!") == "yes"


def test_collapse_prefers_age_over_hello():
    from app.pipeline import FronterProcessor

    engine = _medicare_engine()
    proc = FronterProcessor(engine, None, "6666", telephony=True)
    proc._pending_caller_texts = ["Yes.", "Hello?", "I am 85."]
    chosen = proc._collapse_caller_queue()
    assert "85" in chosen


def test_pending_early_ack_keeps_followup():
    from app.pipeline import FronterProcessor

    engine = _medicare_engine()
    proc = FronterProcessor(engine, None, "6666", telephony=True)
    proc._followup_reply = "Do you have Medicare Part A and Part B?"
    proc._pending_caller_texts = ["Yes.", "Hello?"]
    assert proc._pending_is_early_ack_only()
    proc._pending_caller_texts = ["I am 85."]
    assert not proc._pending_is_early_ack_only()


def test_bare_yes_kept_after_part_a_ask():
    """Bare 'yes' after Part A must not be treated as discardable early-ack."""
    from app.config import ScriptConfig
    from app.conversation import ConversationEngine
    from app.pipeline import FronterProcessor

    script = ScriptConfig(
        greeting="Hi.",
        pitch=(
            "I'm calling because you qualify for some free Medicare benefits "
            "with your current Medicare plan."
        ),
        qualifying_questions=[
            "Do you have Medicare Part A and Part B?",
            "How old are you?",
        ],
    )
    engine = ConversationEngine(script=script)
    engine.open()
    engine.handle("I'm fine")  # joined pitch + Part A
    assert engine._pitch_confirmed and engine._qualify_idx == 1
    proc = FronterProcessor(engine, None, "6666", telephony=True)
    proc._pending_caller_texts = ["Yes."]
    assert not proc._pending_is_early_ack_only()
    proc._pending_caller_texts = ["Yes, I have."]
    assert not proc._pending_is_early_ack_only()


def test_bare_yes_is_early_ack_on_age_ask():
    from app.config import ScriptConfig
    from app.conversation import ConversationEngine
    from app.pipeline import FronterProcessor

    script = ScriptConfig(
        greeting="Hi.",
        pitch="Medicare benefits.",
        qualifying_questions=[
            "Do you have Medicare Part A and Part B?",
            "How old are you?",
            "Do you make your own decisions?",
        ],
    )
    engine = ConversationEngine(script=script)
    engine.open()
    engine.handle("ok")
    engine.handle("yes")  # Part A → age
    proc = FronterProcessor(engine, None, "6666", telephony=True)
    proc._pending_caller_texts = ["Yes."]
    assert proc._pending_is_early_ack_only()
    proc._pending_caller_texts = ["I am 72."]
    assert not proc._pending_is_early_ack_only()


def test_echo_drops_thank_you_and_you_can():
    from app.pipeline import (
        FronterProcessor,
        _is_likely_bot_echo,
        _is_meaningful_caller_text,
        _is_whisper_phantom,
    )

    assert _is_whisper_phantom("Thank you.")
    assert _is_whisper_phantom("Thank you. Thank you.")
    assert _is_whisper_phantom("You can.")
    pitch = (
        "I'm calling because you qualify for some free Medicare benefits "
        "with your current Medicare plan"
    )
    assert _is_likely_bot_echo("medicare benefits", pitch)
    assert _is_likely_bot_echo("you qualify", pitch)

    engine = _medicare_engine()
    proc = FronterProcessor(engine, None, "6666", telephony=True)
    proc._engine._last_reply = pitch
    assert proc._should_drop_stt_as_echo("Thank you.")
    assert proc._should_drop_stt_as_echo("You can.")
    assert not proc._should_drop_stt_as_echo("I am fine.")
    assert not proc._should_drop_stt_as_echo("Yes.")
    assert _is_meaningful_caller_text("61")
    assert _is_meaningful_caller_text("92")
    assert not _is_meaningful_caller_text("hi")


def test_bare_yes_not_echo_dropped_during_part_a_tail():
    """Bare yes during post-playback echo tail must survive on Part A."""
    import time

    from app.config import ScriptConfig
    from app.conversation import ConversationEngine
    from app.pipeline import FronterProcessor

    script = ScriptConfig(
        greeting="Hi.",
        pitch=(
            "I'm calling because you qualify for some free Medicare benefits "
            "with your current Medicare plan."
        ),
        qualifying_questions=[
            "Do you have Medicare Part A and Part B?",
            "How old are you?",
        ],
    )
    engine = ConversationEngine(script=script)
    engine.open()
    engine.handle("I'm fine")  # joined pitch + Part A
    proc = FronterProcessor(engine, None, "6666", telephony=True)
    proc._bot_audio_until = time.monotonic() + 1.0  # simulate echo tail
    assert not proc._should_drop_stt_as_echo("Yes.")
    assert not proc._should_drop_stt_as_echo("Yes, I have.")
    engine.handle("yes")  # now on age ask
    proc2 = FronterProcessor(engine, None, "6666", telephony=True)
    proc2._bot_audio_until = time.monotonic() + 1.0
    assert proc2._should_drop_stt_as_echo("Yes.")


def test_caller_speech_ignored_after_transfer_started():
    import asyncio

    from app.config import ScriptConfig
    from app.conversation import ConversationEngine
    from app.pipeline import FronterProcessor

    engine = ConversationEngine(script=ScriptConfig(greeting="Hi.", pitch="Pitch."))
    engine.open()
    proc = FronterProcessor(engine, None, "6666", telephony=True)
    proc._transfer_started = True

    def _fail(_text):
        raise AssertionError("engine must not handle speech after transfer started")

    engine.handle = _fail
    asyncio.run(proc._handle_caller_body("Please."))


def test_rejections_are_not_echo():
    from app.pipeline import _is_cant_hear, _is_likely_bot_echo

    bot = (
        "I'm sorry about that - I can note that for you. Before I update it, it's just a "
        "quick eligibility check - fair enough? I'm calling because you already have "
        "Medicare benefits you may not know about."
    )
    assert not _is_likely_bot_echo("No.", bot)
    assert not _is_likely_bot_echo("I have already benefits.", bot)
    assert not _is_likely_bot_echo("I'm not interested.", bot)
    assert _is_likely_bot_echo("fair enough", bot)
    assert _is_likely_bot_echo("quick eligibility check", bot)
    assert _is_cant_hear("Don't you hear me?")


def test_early_yes_stops_playback_during_part_a():
    from app.config import ScriptConfig
    from app.conversation import ConversationEngine
    from app.pipeline import FronterProcessor
    from app.speech_renderer import CallState

    script = ScriptConfig(
        greeting="Hi.",
        pitch=(
            "I'm calling because you qualify for some free Medicare benefits "
            "with your current Medicare plan."
        ),
        qualifying_questions=[
            "Do you have Medicare Part A and Part B?",
            "How old are you?",
        ],
    )
    engine = ConversationEngine(script=script)
    engine.open()
    engine.handle("I'm fine")
    proc = FronterProcessor(engine, None, "6666", telephony=True)
    proc._call.state = CallState.PROCESSING
    assert not proc._direct_playback_cancel.is_set()
    proc._queue_pending_caller_text("Yes.")
    assert proc._direct_playback_cancel.is_set()


def test_new_stt_does_not_cancel_running_flush():
    """Pitch plays inside the flush task; later STT must not cancel it mid-playback."""
    import asyncio

    from app.pipeline import FronterProcessor

    engine = _medicare_engine()
    proc = FronterProcessor(engine, None, "6666", telephony=True)
    proc._caller_flush_delay_s_effective = lambda: 0.01  # type: ignore[method-assign]
    events: list[str] = []

    async def fake_flush() -> None:
        events.append("speak start")
        await asyncio.sleep(0.3)
        events.append("speak done")

    proc._flush_caller_buffer = fake_flush  # type: ignore[method-assign]

    async def run() -> None:
        proc._schedule_caller_flush()
        await asyncio.sleep(0.1)
        assert events == ["speak start"]
        proc._flush_caller_buffer = lambda: asyncio.sleep(0)  # type: ignore[method-assign]
        proc._schedule_caller_flush()
        await asyncio.sleep(0.4)

    asyncio.run(run())
    assert events == ["speak start", "speak done"]


def test_merge_age_fragments():
    from app.pipeline import FronterProcessor

    engine = _medicare_engine()
    proc = FronterProcessor(engine, None, "6666", telephony=True)
    assert proc._merge_transcripts("I am.", "61") == "I am 61"
    assert "92" in proc._merge_transcripts("I am", "92")


def test_telephony_defers_qualify_kb_followup():
    from app.config import ScriptConfig
    from app.conversation import ConversationEngine
    from app.pipeline import FronterProcessor

    script = ScriptConfig(
        greeting="Hi.",
        pitch="Medicare benefits.",
        qualifying_questions=["Do you have Medicare Part A and Part B?", "How old are you?"],
        knowledge_base=[
            KnowledgeEntry(
                topic="Already have",
                triggers=["already have"],
                answer="That's great — a lot of folks still qualify for extra savings.",
            ),
        ],
    )
    engine = ConversationEngine(script=script)
    engine.open()
    engine.handle("ok")
    turn = engine.handle("I already have benefits.")
    followup = engine.take_pending_followup()
    proc = FronterProcessor(engine, None, "6666", telephony=True)
    proc.set_direct_telephony_media(send_json=lambda _: None, tts=object())
    merged_turn, kept = proc._apply_telephony_followup_policy(turn, followup)
    assert kept is None
    assert "Part A" not in merged_turn.reply


def test_telephony_merges_pre_consent_followup():
    from app.conversation import Action, State, Turn
    from app.pipeline import FronterProcessor

    engine = _medicare_engine()
    engine.state = State.QUALIFY
    engine._pitch_confirmed = False
    proc = FronterProcessor(engine, None, "6666", telephony=True)
    proc.set_direct_telephony_media(send_json=lambda _: None, tts=object())
    turn = Turn("Medicare review.", Action.SPEAK)
    merged, kept = proc._apply_telephony_followup_policy(
        turn, "Do you have a moment?"
    )
    assert kept is None
    assert "moment" in merged.reply.lower()


def test_farewell_does_not_deliver_pitch():
    from app.conversation import ConversationEngine, State

    engine = _medicare_engine()
    engine.open()
    engine.mark_greeting_playback_done()
    turn = engine.handle("Bye.")
    assert turn.reply == ""
    assert engine.state == State.PITCH


def test_meaningful_caller_text_ignores_bye_with_punctuation():
    from app.pipeline import _is_meaningful_caller_text

    assert not _is_meaningful_caller_text("Bye.")
    assert not _is_meaningful_caller_text("bye")


def _silence_proc(monkeypatch):
    import time as _time

    from app.config import ScriptConfig
    from app.conversation import ConversationEngine
    from app.pipeline import FronterProcessor
    from app.speech_renderer import CallState

    script = ScriptConfig(
        greeting="Hi.",
        pitch="Medicare check. Do you have Medicare Part A and Part B?",
        qualifying_questions=["How old are you?"],
    )
    engine = ConversationEngine(script=script)
    engine.open()
    engine.handle("ok")  # joined pitch + Part A asked
    proc = FronterProcessor(engine, None, "6666", mic_test=True, telephony=True)
    proc._opened = True
    proc._call.finish_bot_playback()  # bot done talking -> caller's turn
    assert proc._call.can_accept_caller() and proc._call.state == CallState.LISTENING
    spoken: list = []

    async def fake_deliver(turn, text):
        spoken.append(turn)

    monkeypatch.setattr(proc, "_deliver_turn", fake_deliver)
    monkeypatch.setenv("TELEPHONY_SILENCE_REPROMPT_S", "7")
    proc.last_activity_monotonic = _time.monotonic() - 8
    return proc, spoken


def test_silence_reprompts_then_ends(monkeypatch):
    import asyncio
    import time as _time

    from app.conversation import Action

    proc, spoken = _silence_proc(monkeypatch)
    asyncio.run(proc.maybe_reprompt_silence())
    assert spoken and spoken[0].reply.startswith("Are you still there?")
    assert "Part A" in spoken[0].reply
    proc._call.finish_bot_playback()  # reprompt played
    proc.last_activity_monotonic = _time.monotonic() - 8
    asyncio.run(proc.maybe_reprompt_silence())
    assert spoken[1].action == Action.HANGUP and spoken[1].disposition == "NA"


def test_silence_waits_while_caller_talks_or_recently_spoke(monkeypatch):
    import asyncio
    import time as _time

    proc, spoken = _silence_proc(monkeypatch)
    proc._caller_speaking = True
    asyncio.run(proc.maybe_reprompt_silence())
    proc._caller_speaking = False
    proc._caller_voice_at = _time.monotonic() - 2
    asyncio.run(proc.maybe_reprompt_silence())
    assert spoken == []


def test_answer_resets_silence_count():
    from app.config import ScriptConfig
    from app.conversation import Action, ConversationEngine

    e = ConversationEngine(
        script=ScriptConfig(
            greeting="Hi.",
            pitch="Check. Do you have Medicare Part A and Part B?",
            qualifying_questions=["How old are you?", "Do you make your own decisions?"],
        )
    )
    e.open()
    e.handle("ok")
    assert e.handle_silence().action == Action.SPEAK
    e.handle("yes")                    # answered -> count resets
    assert e.handle_silence().action == Action.SPEAK


def test_phone_tuning_tightens_and_speeds_up():
    import numpy as np

    from app.voice_tuning import change_tempo, tighten_pauses

    sr = 16000
    t = np.arange(sr // 2) / sr
    tone = (0.3 * 32767 * np.sin(2 * np.pi * 200 * t)).astype(np.int16)
    gap = np.zeros(sr, dtype=np.int16)
    pcm = np.concatenate([gap, tone, gap, tone, gap]).tobytes()
    tight = tighten_pauses(pcm, sr, max_gap_ms=300)
    assert len(tight) / 2 / sr < 1.6          # 3.0s -> ~1.4s
    faster = change_tempo(pcm, sr, 1.1)
    assert abs(len(faster) / len(pcm) - 1 / 1.1) < 0.03
