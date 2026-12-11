from app.config import ScriptConfig
from app.conversation import Action, ConversationEngine, Intent, heuristic_classifier
from app.models import KnowledgeEntry


def make_engine() -> ConversationEngine:
    script = ScriptConfig(
        greeting="Hi there.",
        pitch="We cut your power bill. Do you own your home?",
        qualifying_questions=["Do you own your home?", "Is your bill over 100 dollars?"],
    )
    return ConversationEngine(script=script)


def test_heuristic_classifier():
    assert heuristic_classifier("yes I do") == Intent.POSITIVE
    assert heuristic_classifier("I'm fine") == Intent.POSITIVE
    assert heuristic_classifier("not interested") == Intent.NEGATIVE
    assert heuristic_classifier("no") == Intent.NEGATIVE
    assert heuristic_classifier("not") == Intent.UNCLEAR
    assert heuristic_classifier("nothing") == Intent.UNCLEAR
    assert heuristic_classifier("know") == Intent.UNCLEAR
    assert heuristic_classifier("how much does it cost?") == Intent.QUESTION
    assert heuristic_classifier("okay, what do you want?") == Intent.QUESTION
    assert heuristic_classifier("why are you calling me") == Intent.QUESTION
    assert heuristic_classifier("is this a scam") == Intent.QUESTION
    assert heuristic_classifier("") == Intent.UNCLEAR


def test_opens_with_greeting():
    e = make_engine()
    turn = e.open()
    assert turn.reply == "Hi there."
    assert turn.action == Action.SPEAK


def test_not_interested_soft_rebuttal_then_hangup():
    e = make_engine()
    e.open()
    turn = e.handle("not interested")
    assert turn.action == Action.SPEAK
    assert "eligibility" in turn.reply.lower()
    turn2 = e.handle("no stop calling")
    assert turn2.action == Action.HANGUP


def test_unclear_during_qualify_repeats_question():
    e = make_engine()
    e.open()
    e.handle("ok")
    e.handle("yes")
    turn = e.handle("wow")
    assert turn.action == Action.SPEAK
    assert turn.reply == "Do you own your home?"


def test_qualified_lead_transfers():
    e = make_engine()
    e.open()
    e.handle("ok")                 # pitch delivered, enter QUALIFY
    e.handle("yes")                # ask q1
    e.handle("yes")                # ask q2
    turn = e.handle("yes")         # all qualifiers answered -> qualified
    assert turn.action == Action.TRANSFER


def test_unqualified_lead_ends():
    e = make_engine()
    e.open()
    e.handle("ok")
    e.handle("no")
    turn = e.handle("no, not interested")
    assert turn.action == Action.HANGUP


def test_kb_question_during_qualify_not_repeat():
    from app.knowledge import answer_offscript as kb_answer

    script = ScriptConfig(
        greeting="Hi.",
        pitch="Medicare review. Ready?",
        qualifying_questions=["Do you have Part A and B?", "Interested in plan review?"],
        knowledge_base=[
            KnowledgeEntry(
                topic="How much does it cost",
                triggers=["how much", "cost", "price"],
                answer="The review is free.",
            ),
        ],
    )
    e = ConversationEngine(
        script=script,
        answer_offscript=lambda q, ctx: kb_answer(q, ctx, script.knowledge_base),
    )
    e.open()
    e.handle("ok")
    e.handle("yes")
    turn = e.handle("how much does it cost")
    assert "free" in turn.reply.lower()
    assert turn.reply != "Do you have Part A and B?"


def test_thank_you_before_consent_advances_to_qualify():
    script = ScriptConfig(
        greeting="Hi.",
        pitch=(
            "Great — I'll be quick. I'm calling about your Medicare plan. "
            "Do you have a moment for a quick eligibility check?"
        ),
        qualifying_questions=["Do you have Part A and B?"],
    )
    e = ConversationEngine(script=script)
    e.open()
    e.handle("I'm good")
    turn = e.handle("thank you")
    assert "Part A" in turn.reply
    assert "eligibility check" not in turn.reply.lower()


def test_thank_you_during_pitch_playback_does_not_repeat_consent():
    """Simulates caller saying thank you while bot is still playing the pitch."""
    script = ScriptConfig(
        greeting="Hi.",
        pitch=(
            "Great — I'll be quick. I'm calling about your Medicare plan. "
            "Do you have a moment for a quick eligibility check?"
        ),
        qualifying_questions=["Do you have Part A and B?"],
    )
    e = ConversationEngine(script=script)
    e.open()
    pitch_turn = e.handle("I'm good")
    assert "Medicare plan" in pitch_turn.reply
    follow = e.take_pending_followup()
    assert "eligibility check" in follow.lower()
    turn = e.handle("thank you")
    assert "Part A" in turn.reply
    assert turn.reply != "Do you have a moment for a quick eligibility check?"


def test_unclear_after_pitch_uses_short_prompt_not_repeat():
    script = ScriptConfig(
        greeting="Hi.",
        pitch=(
            "Great — I'll be quick. I'm calling about your Medicare plan. "
            "Do you have a moment for a quick eligibility check?"
        ),
        qualifying_questions=["Do you have Part A and B?"],
    )
    e = ConversationEngine(
        script=script,
        answer_offscript=lambda q, ctx: "",
    )
    e.open()
    e.handle("I'm good")
    turn = e.handle("huh")
    assert "yes or no" in turn.reply.lower()
    assert "eligibility check" not in turn.reply.lower()


def test_offscript_miss_escalates_not_repeat():
    script = ScriptConfig(
        greeting="Hi.",
        pitch="Medicare review. Do you have a moment?",
        qualifying_questions=["Do you have Part A and B?"],
    )
    e = ConversationEngine(
        script=script,
        answer_offscript=lambda q, ctx: "",
    )
    e.open()
    e.handle("I'm good")
    t1 = e.handle("what is the weather")
    t2 = e.handle("tell me a joke")
    # Pitch already asked consent — escalate skips the verbatim repeat.
    assert "yes or no" in t1.reply.lower()
    assert t1.reply == t2.reply


def test_greeting_ack_does_not_advance_qualify():
    e = make_engine()
    e.open()
    e.handle("ok")
    e.handle("yes")
    turn = e.handle("I'm fine")
    assert turn.reply == "Do you own your home?"


def test_pitch_blocked_until_greeting_playback_done():
    from app.conversation import ConversationEngine, State
    from app.config import ScriptConfig

    e = ConversationEngine(
        script=ScriptConfig(
            greeting="Hi, how are you?",
            pitch="Medicare benefits review.",
            qualifying_questions=["Do you have Part A and B?"],
        )
    )
    e.begin_telephony_greeting()
    e.open()
    assert e.state == State.PITCH
    held = e.handle("Okay.")
    assert held.reply == ""
    e.mark_greeting_playback_done()
    pitch = e.handle("I'm fine.")
    assert "Medicare" in pitch.reply or "Part A" in pitch.reply


def test_loose_positive_does_not_skip_qualifiers():
    e = make_engine()
    e.open()
    e.handle("ok")
    e.handle("yes")
    turn = e.handle("good")
    assert turn.reply == "Do you own your home?"
    assert "100 dollars" not in turn.reply


def test_garbled_yeah_does_not_advance_qualify():
    script = ScriptConfig(
        greeting="Hi.",
        pitch="Medicare review. Do you have a moment?",
        qualifying_questions=[
            "Do you have Part A and B?",
            "Are you interested in reviewing your plan options this year?",
        ],
    )
    e = ConversationEngine(script=script)
    e.open()
    e.handle("ok")
    e.handle("yes")
    turn = e.handle("Oh yeah, I think that's a bit.")
    assert "Part A" in turn.reply
    assert "plan options" not in turn.reply


def test_soft_go_on_advances_qualify():
    script = ScriptConfig(
        greeting="Hi.",
        pitch="Medicare review. Do you have a moment?",
        qualifying_questions=["Do you have Part A and B?", "Interested in plan review?"],
    )
    e = ConversationEngine(script=script)
    e.open()
    e.handle("ok")
    e.handle("yes")
    turn = e.handle("okay, go on")
    assert "plan review" in turn.reply.lower() or "Interested" in turn.reply


def test_fsm_fallback_lines_in_telephony_cache():
    from app.pipeline import _script_cache_lines
    from app.speech_renderer import prepare_for_speech

    script = make_engine().script
    cache = set(_script_cache_lines(script, telephony=True))
    assert prepare_for_speech("Sorry — could you say yes or no?") in cache
    assert prepare_for_speech("Sorry, could you repeat that?") in cache


def test_all_right_during_qualify_advances():
    e = make_engine()
    e.open()
    e.handle("ok")
    e.handle("yes")
    e.handle("how did you get my number")
    turn = e.handle("all right")
    assert "100 dollars" in turn.reply or "bill" in turn.reply.lower()


def test_soft_ack_during_consent_advances():
    e = make_engine()
    e.open()
    e.handle("ok")
    turn = e.handle("I think that's good")
    assert turn.reply == "Do you own your home?"


def test_unclear_question_during_pitch_delivers_pitch():
    e = make_engine()
    e.open()
    turn = e.handle("That's what?")
    assert "power bill" in turn.reply.lower() or "own your home" in turn.reply.lower()


def test_kb_already_have_reanchors_qualify_question():
    from app.knowledge import answer_offscript as kb_answer

    script = ScriptConfig(
        greeting="Hi.",
        pitch="Medicare review. Do you have a moment?",
        qualifying_questions=[
            "Do you have Part A and B?",
            "Are you interested in reviewing your plan options this year?",
        ],
        knowledge_base=[
            KnowledgeEntry(
                topic="Already have benefits",
                triggers=["already have"],
                answer="That's great — a lot of folks still qualify for extra savings.",
            ),
        ],
    )
    e = ConversationEngine(
        script=script,
        answer_offscript=lambda q, ctx: kb_answer(q, ctx, script.knowledge_base),
    )
    e.open()
    e.handle("ok")
    e.handle("yes")
    e.handle("yes")
    turn = e.handle("I already have benefits")
    assert "great" in turn.reply.lower()
    assert "plan options" not in turn.reply.lower()
    assert "plan options" in e.take_pending_followup().lower()


def test_all_right_after_kb_advances_to_qualify():
    from app.knowledge import answer_offscript as kb_answer

    script = ScriptConfig(
        greeting="Hi.",
        pitch="Medicare review. Do you have a moment?",
        qualifying_questions=["Do you have Part A and B?"],
        knowledge_base=[
            KnowledgeEntry(
                topic="How did you get my number",
                triggers=["how did you get"],
                answer="Your number came from a public Medicare outreach list.",
            ),
        ],
    )
    e = ConversationEngine(
        script=script,
        answer_offscript=lambda q, ctx: kb_answer(q, ctx, script.knowledge_base),
    )
    e.open()
    e.handle("ok")
    e.handle("how did you get my name")
    turn = e.handle("all right")
    assert "Part A" in turn.reply
    assert "eligibility check" not in turn.reply.lower()


def test_kb_how_did_you_get_number_reanchors_pitch_consent():
    from app.knowledge import answer_offscript as kb_answer

    script = ScriptConfig(
        greeting="Hi.",
        pitch="Great — I'll be quick. I'm calling about your Medicare plan. Do you have a moment for a quick eligibility check?",
        qualifying_questions=["Do you have Part A and B?"],
        knowledge_base=[
            KnowledgeEntry(
                topic="How did you get my number",
                triggers=["how did you get my number"],
                answer="Your number came from a public Medicare outreach list.",
            ),
        ],
    )
    e = ConversationEngine(
        script=script,
        answer_offscript=lambda q, ctx: kb_answer(q, ctx, script.knowledge_base),
    )
    e.open()
    e.handle("I'm good")
    turn = e.handle("how did you get my number")
    assert "outreach list" in turn.reply.lower()
    assert "eligibility check" not in turn.reply.lower()
    follow = e.take_pending_followup()
    assert "moment" in follow.lower() or "eligibility" in follow.lower()


def test_kb_already_have_benefits_during_qualify():
    from app.knowledge import answer_offscript as kb_answer

    script = ScriptConfig(
        greeting="Hi.",
        pitch="Medicare review. Do you have a moment?",
        qualifying_questions=["Do you have Part A and B?", "Interested in plan review?"],
        knowledge_base=[
            KnowledgeEntry(
                topic="Already have benefits",
                triggers=["already have", "already on medicare"],
                answer="That's great — a lot of folks still qualify for extra savings.",
            ),
        ],
    )
    e = ConversationEngine(
        script=script,
        answer_offscript=lambda q, ctx: kb_answer(q, ctx, script.knowledge_base),
    )
    e.open()
    e.handle("ok")
    e.handle("yes")
    e.handle("yes")
    turn = e.handle("I already have benefits")
    assert "great" in turn.reply.lower() or "savings" in turn.reply.lower()
    assert "plan review" not in turn.reply.lower()
    assert "plan review" in e.take_pending_followup().lower()


def test_third_kb_in_pitch_advances_to_pitch():
    from app.knowledge import answer_offscript as kb_answer

    script = ScriptConfig(
        greeting="Hi.",
        pitch="Medicare review. Ready?",
        qualifying_questions=["Do you have Part A and B?"],
        knowledge_base=[
            KnowledgeEntry(
                topic="Who are you with",
                triggers=["who are you"],
                answer="Alex from ABC Benefits.",
            ),
        ],
    )
    e = ConversationEngine(
        script=script,
        answer_offscript=lambda q, ctx: kb_answer(q, ctx, script.knowledge_base),
    )
    e.open()
    e.handle("who are you")
    e.handle("who is calling")
    turn = e.handle("why are you calling me")
    assert "Medicare review" in turn.reply

def test_age_answer_advances_qualify():
    from app.conversation import _extract_age_years, _age_qualify_result

    assert _extract_age_years("I am 90 years old.") == 90
    assert _extract_age_years("I am 75.") == 75
    assert _extract_age_years("75") == 75
    assert _age_qualify_result("I am 75.") == "yes"
    assert _age_qualify_result("I am 40.") == "no"

    script = ScriptConfig(
        greeting="Hi.",
        pitch="Medicare benefits. Do you have a moment?",
        qualifying_questions=["How old are you?", "Do you make your own decisions?"],
    )
    e = ConversationEngine(script=script)
    e.open()
    e.handle("ok")
    e.take_pending_followup()  # consent
    turn = e.handle("yes")  # -> Part A (auto-prepended for Medicare)
    assert "Part A" in turn.reply
    turn = e.handle("yes")  # Part A -> age
    assert turn.reply == "How old are you?"
    turn = e.handle("I am 75.")
    assert turn.reply == "Do you make your own decisions?"
    turn2 = e.handle("yes")
    assert turn2.action == Action.TRANSFER


def test_age_answer_not_hijacked_by_kb():
    from app.knowledge import answer_offscript as kb_answer

    script = ScriptConfig(
        greeting="Hi.",
        pitch="Medicare benefits. Do you have a moment?",
        qualifying_questions=["How old are you?", "Do you make your own decisions?"],
        knowledge_base=[
            KnowledgeEntry(
                topic="Age confirm",
                triggers=["years old", "I am"],
                answer="Just to confirm you qualify - what age are you?",
            ),
        ],
    )
    e = ConversationEngine(
        script=script,
        answer_offscript=lambda q, ctx: kb_answer(q, ctx, script.knowledge_base),
    )
    e.open()
    e.handle("ok")
    e.take_pending_followup()
    e.handle("yes")  # Part A
    turn = e.handle("yes")  # -> age
    assert turn.reply == "How old are you?"
    turn = e.handle("I am 90 years old.")
    assert "confirm you qualify" not in turn.reply.lower()
    assert turn.reply == "Do you make your own decisions?"


def test_pitch_queues_medicare_consent_followup():
    script = ScriptConfig(
        greeting="Hi, how are you?",
        pitch=(
            "I'm calling because you qualify for some free Medicare benefits "
            "with your current Medicare plan. Do you have Medicare Part A and Part B?"
        ),
        qualifying_questions=["How old are you?", "Do you make your own decisions?"],
    )
    e = ConversationEngine(script=script)
    e.open()
    turn = e.handle("I am good")
    assert "Part A" in turn.reply
    assert "qualify" in turn.reply.lower()
    assert not e.take_pending_followup()
    turn2 = e.handle("Yes.")
    assert "old" in turn2.reply.lower()


def test_pitch_then_part_a_then_age_order():
    script = ScriptConfig(
        greeting="Hi, how are you?",
        pitch=(
            "I'm calling because you qualify for some free Medicare benefits "
            "with your current Medicare plan."
        ),
        qualifying_questions=[
            "Do you have Medicare Part A and Part B?",
            "How old are you?",
            "Do you make your own decisions?",
        ],
    )
    e = ConversationEngine(script=script)
    e.open()
    turn = e.handle("I'm fine")
    # Joined: pitch + Part A in one turn; yes advances to age.
    assert "Part A" in turn.reply
    assert "qualify" in turn.reply.lower()
    turn = e.handle("Yes")
    assert turn.reply == "How old are you?"
    turn = e.handle("I am 82.")
    assert turn.reply == "Do you make your own decisions?"


def test_medicare_prepends_part_a_when_script_starts_at_age():
    script = ScriptConfig(
        greeting="Hi.",
        pitch=(
            "I'm calling because you qualify for some free Medicare benefits "
            "with your current Medicare plan."
        ),
        qualifying_questions=["How old are you?", "Do you make your own decisions?"],
    )
    e = ConversationEngine(script=script)
    e.open()
    turn = e.handle("I'm fine")
    assert "Part A" in turn.reply
    turn = e.handle("Yes")
    assert "old" in turn.reply.lower()


def test_yeah_i_dont_know_is_not_qualify_yes():
    from app.conversation import _is_qualify_yes

    assert _is_qualify_yes("Yes.")
    assert _is_qualify_yes("Yes, I do.")
    assert _is_qualify_yes("Yes, I have.")
    assert _is_qualify_yes("Yes, I make.")
    assert not _is_qualify_yes("Yeah, I don't know.")
    assert not _is_qualify_yes("Yes but I'm not sure.")
    assert not _is_qualify_yes("No.")


def test_i_dont_know_how_i_think_does_not_transfer():
    script = ScriptConfig(
        greeting="Hi.",
        pitch=(
            "I'm calling because you qualify for some free Medicare benefits "
            "with your current Medicare plan."
        ),
        qualifying_questions=["How old are you?", "Do you make your own decisions?"],
        transfer_line="Perfect — transferring you now.",
    )
    e = ConversationEngine(script=script)
    e.open()
    e.handle("I'm fine")
    e.handle("Yes")  # Part A (joined with pitch) → age
    e.handle("I am 90 years old.")
    turn = e.handle("I don't know how I think.")
    assert turn.action != Action.TRANSFER


def test_stale_age_on_decisions_reasks_not_transfer():
    script = ScriptConfig(
        greeting="Hi.",
        pitch="Medicare benefits.",
        qualifying_questions=["How old are you?", "Do you make your own decisions?"],
        transfer_line="Perfect — transferring you now.",
    )
    e = ConversationEngine(script=script)
    e.open()
    e.handle("yes")  # joined pitch+Part A
    e.handle("I am 62")  # age → decisions
    turn = e.handle("62 years old.")
    assert turn.action != Action.TRANSFER
    assert "decision" in turn.reply.lower() or "yes or no" in turn.reply.lower()


def test_decisions_unclear_does_not_transfer():
    script = ScriptConfig(
        greeting="Hi.",
        pitch=(
            "I'm calling because you qualify for some free Medicare benefits "
            "with your current Medicare plan."
        ),
        qualifying_questions=["How old are you?", "Do you make your own decisions?"],
        transfer_line="Perfect — transferring you now.",
    )
    e = ConversationEngine(script=script)
    e.open()
    e.handle("I'm good")
    e.handle("Yes")  # Part A → age
    e.handle("I am 92")
    turn = e.handle("Yeah, I don't know.")
    assert turn.action != Action.TRANSFER
    assert "yes or no" in turn.reply.lower() or "decisions" in turn.reply.lower()


def test_yes_i_have_answers_part_a_not_already_have_kb():
    from app.knowledge import answer_offscript as kb_answer

    script = ScriptConfig(
        greeting="Hi.",
        pitch=(
            "I'm calling because you qualify for some free Medicare benefits "
            "with your current Medicare plan."
        ),
        qualifying_questions=["How old are you?", "Do you make your own decisions?"],
        knowledge_base=[
            KnowledgeEntry(
                topic="Already have benefits",
                triggers=["already have", "already on medicare", "have insurance", "i have"],
                answer=(
                    "That's great - a lot of folks still qualify for extra benefits "
                    "they didn't know about. Worth a quick check?"
                ),
            ),
        ],
    )
    e = ConversationEngine(
        script=script,
        answer_offscript=lambda q, ctx: kb_answer(q, ctx, script.knowledge_base),
    )
    e.open()
    turn = e.handle("I'm good.")
    assert "Part A" in turn.reply
    turn = e.handle("Yes, I have.")
    assert "old" in turn.reply.lower()
    assert "extra benefits" not in turn.reply.lower()


def test_schedule_kb_ignored_during_pitch():
    from app.knowledge import answer_offscript as kb_answer

    script = ScriptConfig(
        greeting="Hi.",
        pitch="Medicare benefits. Do you have a moment?",
        qualifying_questions=["Do you have Medicare Part A and Part B?"],
        knowledge_base=[
            KnowledgeEntry(
                topic="Call me back later",
                triggers=["call me back", "busy", "later", "book", "right now"],
                answer="Sure — what time works best for you tomorrow?",
            ),
        ],
    )
    e = ConversationEngine(
        script=script,
        answer_offscript=lambda q, ctx: kb_answer(q, ctx, script.knowledge_base),
    )
    e.open()
    turn = e.handle("come on a book right now")
    assert "tomorrow" not in turn.reply.lower()
    assert "medicare" in turn.reply.lower() or "moment" in turn.reply.lower() or "qualify" in turn.reply.lower()


def test_okay_does_not_skip_age_question():
    script = ScriptConfig(
        greeting="Hi.",
        pitch="Medicare. Ready?",
        qualifying_questions=["How old are you?", "Do you make your own decisions?"],
    )
    e = ConversationEngine(script=script)
    e.open()
    e.handle("ok")
    e.handle("yes")  # Part A → age
    turn = e.handle("Oh, okay.")
    assert "old" in turn.reply.lower() or "age" in turn.reply.lower()
    assert turn.reply != "Do you make your own decisions?"


def test_soft_no_requeues_consent_followup():
    script = ScriptConfig(
        greeting="Hi, how are you?",
        pitch=(
            "I'm calling because you qualify for some free Medicare benefits "
            "with your current Medicare plan. Do you have Medicare Part A and Part B?"
        ),
        qualifying_questions=["How old are you?"],
    )
    e = ConversationEngine(script=script)
    e.open()
    e.handle("I'm fine")
    # Part A already asked in joined pitch turn
    turn = e.handle("No.")
    assert "eligibility" in turn.reply.lower() or "thirty" in turn.reply.lower()
    follow = e.take_pending_followup()
    assert follow and "Part A" in follow


# --- Call review 2026-12-08: garbled STT + "No." must not hang up a likely lead ---

def _medicare_engine(**kwargs) -> ConversationEngine:
    script = ScriptConfig(
        greeting="Hey, this is Alex calling from Healthcare Benefits. How are you doing today?",
        pitch=(
            "I'm calling to see if you might qualify for additional benefits with your "
            "current Medicare plan. Do you have Medicare Part A and Part B?"
        ),
        qualifying_questions=["How old are you?"],
        not_interested_line="No problem at all, thanks for your time.",
    )
    e = ConversationEngine(script=script, **kwargs)
    e.open()
    return e


def test_reviewed_call_no_longer_hangs_up():
    e = _medicare_engine()
    e.handle("I'm fine.")                       # pitch + Part A/B
    turn = e.handle("You know what I do?")      # garbled "yes I do"
    assert "old" in turn.reply.lower()
    turn = e.handle("Yes.")                     # not an age -> yes/no fallback
    assert turn.reply == "Are you 65 or older?"
    turn = e.handle("Later o'clock.")           # STT garbage is NOT a refusal
    assert turn.action == Action.SPEAK
    assert "eligibility" not in turn.reply.lower()
    assert "65" in turn.reply
    turn = e.handle("laid up.")                 # retries used up, Part A/B was yes
    assert turn.action == Action.TRANSFER


def test_no_to_age_fallback_is_an_answer_not_a_hangup():
    e = _medicare_engine()
    e.handle("I'm fine.")
    e.handle("Yes I do.")
    e.handle("hmm")                             # -> "Are you 65 or older?"
    turn = e.handle("No.")
    # Treated as the answer "under 65" — no rebuttal, no opt-out. The existing
    # majority rule (Part A/B yes = 1 of 2) then decides; here that is a transfer.
    assert turn.action == Action.TRANSFER
    assert "eligibility" not in turn.reply.lower()


def test_bare_no_to_age_question_asks_yes_no_version():
    e = _medicare_engine()
    e.handle("I'm fine.")
    e.handle("Yes I do.")
    turn = e.handle("No.")
    assert turn.action == Action.SPEAK
    assert turn.reply == "Are you 65 or older?"


def test_age_fallback_yes_qualifies():
    e = _medicare_engine()
    e.handle("I'm fine.")
    e.handle("Yes I do.")
    e.handle("what")
    turn = e.handle("yes I am")
    assert turn.action == Action.TRANSFER


def test_spoken_age_words_are_understood():
    from app.conversation import _extract_age_years

    assert _extract_age_years("I'm sixty five") == 65
    assert _extract_age_years("eighty-two years old") == 82
    assert _extract_age_years("ninety") == 90
    assert _extract_age_years("a hundred") == 100
    e = _medicare_engine()
    e.handle("I'm fine.")
    e.handle("Yes I do.")
    assert e.handle("I'm seventy one").action == Action.TRANSFER


def test_explicit_opt_out_hangs_up_with_dnc():
    e = _medicare_engine()
    e.handle("I'm fine.")
    turn = e.handle("please take me off your list")
    assert turn.action == Action.HANGUP
    assert turn.disposition == "DNC"
    assert "list" in turn.reply.lower()


def test_later_and_busy_words_alone_are_not_refusals():
    from app.conversation import heuristic_classifier

    assert heuristic_classifier("later o'clock") != Intent.NEGATIVE
    assert heuristic_classifier("I'm busy right now") == Intent.NEGATIVE
    assert heuristic_classifier("call me back later") == Intent.NEGATIVE


def test_part_a_no_still_gets_soft_rebuttal():
    e = _medicare_engine()
    e.handle("I'm fine.")
    turn = e.handle("No.")
    assert turn.action == Action.SPEAK
    assert e.take_pending_followup().startswith("Do you have Medicare Part A")


def test_interpreter_reads_garbled_age():
    calls = []

    def interpret(question, utterance):
        calls.append((question, utterance))
        return {"answer": "unclear", "age": 80}

    e = _medicare_engine(interpret_answer=interpret)
    e.handle("I'm fine.")
    e.handle("Yes I do.")
    turn = e.handle("Later o'clock.")
    assert calls == [("How old are you?", "Later o'clock.")]
    assert turn.action == Action.TRANSFER


def test_interpreter_failure_falls_back_to_rules():
    def boom(question, utterance):
        raise RuntimeError("timeout")

    e = _medicare_engine(interpret_answer=boom)
    e.handle("I'm fine.")
    e.handle("Yes I do.")
    assert e.handle("laid up").reply == "Are you 65 or older?"


def test_retry_cap_without_any_yes_moves_on():
    script = ScriptConfig(
        greeting="Hi.",
        pitch="Quick check. Ready?",
        qualifying_questions=["Do you own your home?", "Is your bill over 100 dollars?"],
    )
    e = ConversationEngine(script=script)
    e.open()
    e.handle("ok")
    e.handle("yes")                    # consent -> Q1
    e.handle("hmm")                    # repeat Q1
    e.handle("hmm")                    # yes or no?
    turn = e.handle("hmm")             # give up on Q1 -> Q2 (no yes yet, no transfer)
    assert turn.reply == "Is your bill over 100 dollars?"


def test_gemini_interpretation_parsing():
    from app.gemini import _parse_interpretation

    assert _parse_interpretation('```json\n{"answer": "yes", "age": null}\n```') == {"answer": "yes", "age": None}
    assert _parse_interpretation('{"answer": "maybe", "age": "80"}') == {"answer": "unclear", "age": 80}
    assert _parse_interpretation('{"answer": "no", "age": 7}') == {"answer": "no", "age": None}
    assert _parse_interpretation("not json") is None


def test_new_lines_are_pre_recorded():
    from app.conversation import _AGE_FALLBACK_QUESTION
    from app.pipeline import _script_cache_lines

    from app.speech_renderer import prepare_for_speech

    e = _medicare_engine()
    lines = set(_script_cache_lines(e.script, telephony=True))
    assert prepare_for_speech(_AGE_FALLBACK_QUESTION) in lines
    assert any("off our list" in line for line in lines)


# --- Per-question required answers (dashboard rules) ---------------------------

def _ruled_engine(rules, questions=None, **kw):
    data = {
        "greeting": "Hi.",
        "pitch": "Medicare check. Do you have Medicare Part A and Part B?",
        "qualifying_questions": questions or ["How old are you?", "Are you on Medicaid?"],
        "question_rules": rules,
    }
    e = ConversationEngine(script=ScriptConfig.from_script_json(data), **kw)
    e.open()
    e.handle("I'm fine.")          # pitch + Part A/B (no rule) asked
    return e


def test_min_age_rule_ends_call_when_under():
    e = _ruled_engine([{"require": "min_age", "min_age": 65}, {}])
    e.handle("yes I do")            # Part A/B -> age
    turn = e.handle("I'm 58")
    assert turn.action == Action.HANGUP
    assert "isn't a fit" in turn.reply
    assert turn.disposition == "NI"


def test_min_age_rule_passes_and_continues():
    e = _ruled_engine([{"require": "min_age", "min_age": 65}, {}])
    e.handle("yes I do")
    turn = e.handle("seventy two")
    assert "Medicaid" in turn.reply


def test_min_age_fallback_uses_custom_threshold():
    e = _ruled_engine([{"require": "min_age", "min_age": 70}, {}])
    e.handle("yes I do")
    assert e.handle("hmm").reply == "Are you 70 or older?"
    turn = e.handle("No.")
    assert turn.action == Action.HANGUP      # under 70, on_fail=end


def test_required_no_rule():
    e = _ruled_engine([{}, {"require": "no"}])
    e.handle("yes I do")
    e.handle("I'm 70")
    turn = e.handle("yes")                  # on Medicaid -> fails "must be no"
    assert turn.action == Action.HANGUP


def test_continue_on_fail_finishes_questions_then_no_transfer():
    e = _ruled_engine([{"require": "min_age", "min_age": 65, "on_fail": "continue"}, {}])
    e.handle("yes I do")
    turn = e.handle("I'm 50")
    assert "Medicaid" in turn.reply          # kept going
    turn = e.handle("no")
    assert turn.action == Action.HANGUP      # rule failed earlier -> no transfer
    assert "isn't a fit" in turn.reply       # polite "not a fit", not the opt-out line


def test_strict_rules_replace_majority_rule():
    # Without rules, 1 yes of 3 would not qualify; with rules all passing it transfers.
    e = _ruled_engine([{"require": "min_age", "min_age": 65}, {"require": "no"}])
    e.handle("no thanks")                   # soft rebuttal on Part A
    e.handle("yes I do")
    e.handle("I'm 80")
    turn = e.handle("no")
    assert turn.action == Action.TRANSFER


def test_unclear_answer_never_fails_a_rule():
    e = _ruled_engine([{"require": "min_age", "min_age": 65}, {}])
    e.handle("yes I do")
    e.handle("hmm")                         # -> 65 or older?
    e.handle("hmm")                         # retry
    turn = e.handle("hmm")                  # give up -> Part A was yes -> closer
    assert turn.action == Action.TRANSFER


def test_rules_parse_and_align_with_questions():
    s = ScriptConfig.from_script_json(
        {
            "greeting": "g",
            "pitch": "p",
            "qualifying_questions": ["How old are you?", " ", "Medicaid?"],
            "question_rules": [{"require": "min_age", "min_age": "65"}, {}, {"require": "bogus"}],
        }
    )
    assert s.qualifying_questions == ["How old are you?", "Medicaid?"]
    assert [r.require for r in s.question_rules] == ["min_age", "any"]
    assert s.rule_for("how old are you").min_age == 65


def test_dashboard_edits_reach_running_worker(monkeypatch):
    """Workers load the script once; each call must pick up new rules/lines."""
    import app.supabase_scripts as ss

    script = ScriptConfig(greeting="Hi", pitch="P", qualifying_questions=["How old are you?"])
    data = {
        "greeting": "Hi",
        "pitch": "P",
        "qualifying_questions": ["How old are you?"],
        "question_rules": [{"require": "min_age", "min_age": 65}],
        "transfer_line": "Connecting you now.",
    }

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return [{"script_json": data}]

    class _Client:
        def __init__(self, **_kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def get(self, *_a, **_kw):
            return _Resp()

    monkeypatch.setattr(ss, "supabase_config", lambda: ("https://x", "k"))
    monkeypatch.setattr(ss.httpx, "Client", _Client)
    ss.refresh_transfer_settings(script, "c1")
    assert script.rule_for("How old are you?").min_age == 65
    assert script.transfer_line == "Connecting you now."


# --- Free-form rules: "one of" options and custom AI-checked conditions ----------

def _open_engine(rule, question="Which state do you live in?", **kw):
    return _ruled_engine([rule, {}], questions=[question, "Do you make your own decisions?"], **kw)


def test_one_of_option_passes_without_ai():
    e = _open_engine({"require": "one_of", "options": ["Texas", "Florida"]})
    e.handle("yes I do")                         # Part A/B
    turn = e.handle("I live in Florida")
    assert "decisions" in turn.reply


def test_one_of_other_answer_fails_via_ai():
    checks = []

    def check(question, condition, utterance):
        checks.append(condition)
        return "fail"

    e = _open_engine({"require": "one_of", "options": ["Texas", "Florida"]}, check_condition=check)
    e.handle("yes I do")
    turn = e.handle("Ohio")
    assert turn.action == Action.HANGUP and "isn't a fit" in turn.reply
    assert "Texas, Florida" in checks[0]


def test_custom_condition_pass_and_fail():
    rule = {"require": "custom", "condition": "Pass if they have a Medicare Advantage plan"}

    e = _open_engine(rule, question="What kind of plan do you have?",
                     check_condition=lambda q, c, u: "pass")
    e.handle("yes I do")
    assert "decisions" in e.handle("the advantage one from Humana").reply

    e = _open_engine(rule, question="What kind of plan do you have?",
                     check_condition=lambda q, c, u: "fail")
    e.handle("yes I do")
    assert e.handle("just original Medicare").action == Action.HANGUP


def test_custom_unclear_asks_again_then_closer():
    rule = {"require": "custom", "condition": "Pass if they have a Medicare Advantage plan"}
    e = _open_engine(rule, question="What kind of plan do you have?",
                     check_condition=lambda q, c, u: "unclear")
    e.handle("yes I do")
    assert e.handle("hmm").reply == "What kind of plan do you have?"
    assert e.handle("uh").reply == "Sorry, I didn't catch that. What kind of plan do you have?"
    assert e.handle("eh").action == Action.TRANSFER   # Part A/B yes -> closer checks


def test_custom_bare_no_is_judged_not_treated_as_refusal():
    rule = {"require": "custom", "condition": "Pass if they do NOT smoke"}
    e = _open_engine(rule, question="Do you smoke?",
                     check_condition=lambda q, c, u: "pass" if "no" in u.lower() else "fail")
    e.handle("yes I do")
    assert "decisions" in e.handle("No.").reply


def test_custom_without_ai_moves_on_for_closer():
    rule = {"require": "custom", "condition": "Pass if they have a Medicare Advantage plan"}
    e = _open_engine(rule, question="What kind of plan do you have?")
    e.handle("yes I do")
    assert "decisions" in e.handle("the advantage one").reply


def test_open_rules_parse():
    s = ScriptConfig.from_script_json(
        {
            "greeting": "g",
            "pitch": "p",
            "qualifying_questions": ["State?", "Plan?", "Other?"],
            "question_rules": [
                {"require": "one_of", "options": "Texas, Florida ,"},
                {"require": "custom", "condition": "  Pass if Advantage  "},
                {"require": "custom", "condition": ""},
            ],
        }
    )
    assert s.question_rules[0].options == ["Texas", "Florida"]
    assert s.question_rules[1].condition == "Pass if Advantage"
    assert s.question_rules[2].require == "any"
