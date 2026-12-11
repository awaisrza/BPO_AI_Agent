"""Pure conversation state machine for the fronter.

Deterministic flow (greet -> pitch -> qualify -> transfer/disposition). The LLM is consulted only
for off-script turns via an injectable classifier, which keeps cost and latency down and makes the
core flow unit-testable without any network calls.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Optional

import re

from .config import ScriptConfig
from .knowledge import match_knowledge
from .speech_renderer import prepare_for_speech


class State(str, Enum):
    GREETING = "greeting"
    PITCH = "pitch"
    QUALIFY = "qualify"
    TRANSFER = "transfer"
    END = "end"


class Action(str, Enum):
    SPEAK = "speak"          # say `reply`, keep listening
    TRANSFER = "transfer"    # warm-transfer to a human closer
    HANGUP = "hangup"        # disposition + end the call


class Intent(str, Enum):
    POSITIVE = "positive"
    NEGATIVE = "negative"
    QUESTION = "question"
    UNCLEAR = "unclear"


Classifier = Callable[[str, str], Intent]

_POSITIVE = {
    "yes",
    "yeah",
    "yep",
    "sure",
    "ok",
    "okay",
    "correct",
    "i do",
    "interested",
    "go ahead",
    "fine",
    "good",
    "well",
    "doing well",
    "i'm fine",
    "im fine",
}
_GREETING_ACK = {"good", "fine", "well", "doing well", "i'm fine", "im fine", "great"}
_CONSENT = {
    "yes",
    "yeah",
    "yep",
    "sure",
    "ok",
    "okay",
    "go ahead",
    "interested",
    "correct",
    "i do",
    "all right",
    "alright",
    "got it",
    "i see",
    "sounds good",
    "that's good",
    "that is good",
    "thats good",
    "thank you",
    "thanks",
    "i'm good",
    "im good",
    "i am good",
    "all good",
}
_QUALIFY_YES = {"yes", "yeah", "yep", "sure", "correct", "absolutely", "definitely"}
_QUALIFY_NEGATION_MARKERS = (
    "don't know",
    "do not know",
    "dont know",
    "not sure",
    "don't think",
    "do not think",
    "don't believe",
    "not really",
    "i don't",
    "i do not",
    "i dont",
    "no i",
    "nope",
    "never",
    "can't",
    "cannot",
    "won't",
    "will not",
    "how i think",
    "not that",
    "i guess",
)
_DECISIONS_QUESTION_MARKERS = (
    "make your own",
    "your own decision",
    "own decisions",
    "decision",
)
_AGE_QUESTION_MARKERS = ("how old", "what age", "your age", "age are you", "years old")
_CONSENT_QUESTION_MARKERS = (
    "moment",
    "eligibility check",
    "quick check",
    "have a second",
    "fair enough",
    "thirty seconds",
    "30 seconds",
)
_PART_A_QUESTION = "Do you have Medicare Part A and Part B?"
_SCHEDULE_REPLY_MARKERS = (
    "what time works",
    "call you back",
    "works best for you tomorrow",
    "schedule",
)
# Explicit do-not-call requests: end the call at once, disposition DNC.
_OPT_OUT = (
    "stop calling",
    "stop call me",
    "quit calling",
    "don't call",
    "dont call",
    "do not call",
    "never call",
    "remove me",
    "remove my number",
    "take me off",
    "take my number off",
    "off your list",
    "off the list",
    "lose my number",
    "unsubscribe",
    "stop",
)
# Firm refusals: one soft rebuttal, then a polite exit (disposition NI).
_FIRM_NO = (
    "not interested",
    "no thanks",
    "no thank you",
    "i don't want",
    "i do not want",
    "don't want it",
    "not for me",
    "leave me alone",
)
# "Not now" — soft objection, never an opt-out. Multi-word only: STT garbage such as
# "later o'clock" or "laid up" must not count as a refusal.
_BUSY = (
    "i'm busy",
    "im busy",
    "i am busy",
    "busy right now",
    "kind of busy",
    "call me later",
    "call back later",
    "call me back",
    "not a good time",
    "bad time",
    "not right now",
    "can't talk",
    "cannot talk",
    "driving right now",
)
_BARE_NO = {"no", "nope", "nah", "no no", "no sir", "no ma'am", "no maam", "not really"}
_NEGATIVE = (*_OPT_OUT, *_FIRM_NO, *_BUSY, "no", "nope", "nah")
_STILL_THERE = "Are you still there?"
_AGE_FALLBACK_QUESTION = "Are you 65 or older?"
_AGE_FALLBACK_RETRY = "Sorry — are you 65 or older? Just yes or no is fine."
_QUESTION_MARKERS = (
    "what ",
    "how ",
    "why ",
    "who ",
    "when ",
    "where ",
    "which ",
    "is this ",
    "is it ",
    "are you ",
    "can you ",
    "do you ",
    "does ",
    "tell me ",
    "what do you want",
    "why are you calling",
    "who is calling",
    "who are you",
    "how did you get",
    "how much ",
    "is this a scam",
    "are you a scam",
)


def _matches_phrase(utterance: str, phrases: tuple[str, ...] | set[str]) -> bool:
    u = utterance.strip().lower()
    if not u:
        return False
    ordered = sorted(phrases, key=len, reverse=True)
    for phrase in ordered:
        p = phrase.strip().lower()
        if not p:
            continue
        if " " in p:
            if p in u:
                return True
        elif re.search(rf"\b{re.escape(p)}\b", u):
            return True
    return False


def _looks_like_question(utterance: str) -> bool:
    u = utterance.strip().lower()
    if not u:
        return False
    if u.endswith("?"):
        return True
    if u.startswith(("what", "how", "why", "who", "when", "where", "which", "is ", "are ", "can ", "do ")):
        return True
    return any(marker in u for marker in _QUESTION_MARKERS)


def _is_consent(utterance: str) -> bool:
    return _matches_phrase(utterance, _CONSENT)


def _clean(utterance: str) -> str:
    return re.sub(r"[^\w\s']", " ", (utterance or "").strip().lower()).strip()


def _is_opt_out(utterance: str) -> bool:
    """Explicit 'stop calling / take me off your list' — must be honoured immediately."""
    return _matches_phrase(_clean(utterance), _OPT_OUT)


def _is_firm_no(utterance: str) -> bool:
    return _matches_phrase(_clean(utterance), _FIRM_NO)


def _is_bare_no(utterance: str) -> bool:
    u = " ".join(_clean(utterance).split())
    return u in _BARE_NO


def _is_part_a_question(question: str) -> bool:
    q = (question or "").lower()
    return "part a" in q or "part b" in q or "have medicare" in q


def _has_qualify_negation(utterance: str) -> bool:
    u = utterance.strip().lower()
    if not u:
        return False
    if _matches_phrase(u, _NEGATIVE):
        return True
    return any(marker in u for marker in _QUALIFY_NEGATION_MARKERS)


def _is_qualify_yes(utterance: str) -> bool:
    """True for a clear yes on Part A / decisions — not 'yeah I don't know'."""
    if _has_qualify_negation(utterance):
        return False
    if _is_consent(utterance):
        # Bare consent words only — "yeah, …" with extra doubt is handled above.
        u = utterance.strip().lower().rstrip(".!?")
        if len(u.split()) <= 3 or _matches_phrase(u, ("i do", "i have", "yes i do", "yes i have")):
            return True
        # "yeah" buried in a longer uncertain line is not a clean yes.
        if len(u.split()) > 3:
            return False
        return True
    u = utterance.strip().lower()
    if not u:
        return False
    if _matches_phrase(u, ("i do", "i have", "yes i do", "yes i have", "yes i make")):
        return True
    words = set(u.replace(",", " ").replace(".", " ").split())
    # Require a yes-token and no competing uncertainty for short answers.
    if not (words & _QUALIFY_YES):
        return False
    if len(words) <= 4:
        return True
    return False


def _is_age_question(question: str) -> bool:
    q = (question or "").strip().lower()
    return any(marker in q for marker in _AGE_QUESTION_MARKERS)


def _is_decisions_question(question: str) -> bool:
    q = (question or "").strip().lower()
    return any(marker in q for marker in _DECISIONS_QUESTION_MARKERS)


def _is_consent_question(question: str) -> bool:
    q = (question or "").strip().lower()
    return any(marker in q for marker in _CONSENT_QUESTION_MARKERS)


def _is_schedule_kb_reply(reply: str) -> bool:
    u = (reply or "").strip().lower()
    return any(marker in u for marker in _SCHEDULE_REPLY_MARKERS)


def _looks_like_medicare_script(script: ScriptConfig) -> bool:
    blob = " ".join(
        [
            script.greeting or "",
            script.pitch or "",
            " ".join(script.qualifying_questions or []),
        ]
    ).lower()
    return "medicare" in blob or "part a" in blob


def _ensure_part_a_first(questions: list[str], *, medicare: bool) -> list[str]:
    """Medicare fronter always asks Part A/B before age / other qualifies."""
    if not medicare:
        return questions
    out = list(questions)
    for i, q in enumerate(out):
        if "part a" in q.lower():
            if i == 0:
                return out
            item = out.pop(i)
            return [item, *out]
    return [_PART_A_QUESTION, *out]


_UNITS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9,
}
_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fourty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}


def _spoken_numbers_to_digits(text: str) -> str:
    """'sixty five' / 'eighty-two' / 'a hundred' -> '65' / '82' / '100' (ages only)."""
    t = text.replace("-", " ")
    t = re.sub(r"\b(?:a|one) hundred\b", "100", t)

    def _tens(match: re.Match) -> str:
        tens = _TENS[match.group(1)]
        unit = _UNITS.get(match.group(2) or "", 0)
        return str(tens + unit)

    tens_words = "|".join(_TENS)
    unit_words = "|".join(_UNITS)
    return re.sub(rf"\b({tens_words})(?:\s+({unit_words}))?\b", _tens, t)


def _extract_age_years(utterance: str) -> int | None:
    """Pull a plausible adult age from speech (65, I'm 75, ninety years old, sixty-five)."""
    u = (utterance or "").strip().lower()
    if not u:
        return None
    u = _spoken_numbers_to_digits(u)
    # Prefer patterns with age context first.
    for pattern in (
        r"\b(?:i(?:'?m| am)|age(?:\s+is)?|turned)\s*(\d{2,3})\b",
        r"\b(\d{2,3})\s*(?:years?\s*old|yrs?\s*old|years?)\b",
        r"\b(\d{2,3})\b",
    ):
        match = re.search(pattern, u)
        if not match:
            continue
        age = int(match.group(1))
        if 18 <= age <= 120:
            return age
    return None


def _age_qualify_result(utterance: str) -> str | None:
    """Return 'yes' / 'no' for an age answer, or None if not an age reply."""
    age = _extract_age_years(utterance)
    if age is None:
        return None
    # Medicare fronter: 65+ counts as qualifying; younger is an answered "no".
    return "yes" if age >= 65 else "no"


def _is_greeting_ack_only(utterance: str) -> bool:
    u = utterance.strip().lower()
    if _is_consent(u) or _looks_like_question(u):
        return False
    return _matches_phrase(u, _GREETING_ACK)


def _is_farewell_only(utterance: str) -> bool:
    """Echo/phantom 'bye' during greeting — do not advance into the pitch."""
    u = utterance.strip().lower().rstrip(".!?")
    return u in {
        "bye",
        "goodbye",
        "bye bye",
        "see you",
        "hang up",
        "gotta go",
    }


def heuristic_classifier(utterance: str, _context: str = "") -> Intent:
    u = utterance.strip().lower()
    if not u:
        return Intent.UNCLEAR
    if _is_opt_out(u):
        return Intent.NEGATIVE
    if _looks_like_question(u):
        return Intent.QUESTION
    if _matches_phrase(_clean(u), _NEGATIVE):
        return Intent.NEGATIVE
    if _is_consent(u):
        return Intent.POSITIVE
    if _matches_phrase(u, _POSITIVE):
        return Intent.POSITIVE
    return Intent.UNCLEAR


@dataclass
class Turn:
    reply: str
    action: Action
    # ViciDial status for HANGUP turns: "NI" (not interested) or "DNC" (opt-out).
    disposition: str = "NI"


# Optional model fallback for replies the rules can't read (garbled STT, long answers).
# Called as interpret(question, utterance) -> {"answer": "yes"|"no"|"unclear"|"opt_out"|
# "not_interested", "age": int | None} or None.
Interpreter = Callable[[str, str], Optional[dict]]
# Custom-rule checker: check(question, condition, utterance) -> "pass" | "fail" | "unclear".
ConditionChecker = Callable[[str, str, str], Optional[str]]
_DIDNT_CATCH = "Sorry, I didn't catch that."


def _option_match(utterance: str, options: list[str]) -> bool:
    """True if the reply mentions one of the accepted options (word match)."""
    u = " " + " ".join(_clean(utterance).split()) + " "
    for option in options:
        o = " ".join(_clean(option).split())
        if o and f" {o} " in u:
            return True
    return False


@dataclass
class ConversationEngine:
    script: ScriptConfig = field(default_factory=ScriptConfig)
    classify: Classifier = heuristic_classifier
    answer_offscript: Optional[Callable[[str, str], str]] = None
    interpret_answer: Optional[Interpreter] = None
    check_condition: Optional[ConditionChecker] = None
    # Unclear replies allowed per question before we move on (or transfer).
    max_question_retries: int = 2

    state: State = State.GREETING
    _qualify_idx: int = 0
    _positives: int = 0
    _negatives: int = 0
    _pitch_kb_answers: int = 0
    _max_pitch_kb_answers: int = 2
    _pitch_confirmed: bool = False
    _last_reply: str = ""
    _consent_misses: int = 0
    _unclear_at_qualify: int = 0
    _age_fallback_asked: bool = False
    _silence_prompts: int = 0
    _failed_rules: int = 0
    _answered_kb_pre_consent: bool = False
    _pending_followup: str = ""
    # Telephony: False until direct greeting PCM finishes — blocks pitch on echo STT.
    _greeting_playback_done: bool = True
    _short_prompt: str = "Just a quick yes or no — do you have a moment?"
    # Active qualify list for this call (may prepend Part A stripped from pitch).
    _questions: list[str] = field(default_factory=list)

    def take_pending_followup(self) -> str:
        """Return and clear a deferred follow-up line (e.g. re-ask after KB)."""
        text = self._pending_followup.strip()
        self._pending_followup = ""
        return text

    def _queue_followup(self, text: str) -> None:
        line = (text or "").strip()
        if line:
            self._pending_followup = line

    def mark_greeting_playback_done(self) -> None:
        """Call after greeting audio finishes (ViciDial direct PCM)."""
        self._greeting_playback_done = True

    def begin_telephony_greeting(self) -> None:
        """Reset greeting gate before playing opening line on PSTN."""
        self._greeting_playback_done = False

    def _active_questions(self) -> list[str]:
        return self._questions or list(self.script.qualifying_questions)

    def _consent_prompt(self) -> str:
        pitch = prepare_for_speech(self.script.pitch)
        if pitch:
            sentences = [s.strip() for s in pitch.replace("!", ".").split(".") if s.strip()]
            if sentences:
                last = sentences[-1]
                if "?" in last or last.lower().startswith(
                    ("do you", "can you", "would you", "have you")
                ):
                    return last if last.endswith("?") else f"{last}?"
        return "Do you have a moment for a quick eligibility check?"

    def _kb_only_answer(self, utterance: str) -> str | None:
        match = match_knowledge(utterance, self.script.knowledge_base)
        if not match:
            return None
        return prepare_for_speech(match.answer)

    def _try_offscript(self, utterance: str) -> str | None:
        kb = self._kb_only_answer(utterance)
        if kb:
            return kb
        if self.answer_offscript is None:
            return None
        answer = self.answer_offscript(utterance, self.state.value).strip()
        return answer or None

    def _speak_new(self, reply: str) -> Turn:
        text = reply.strip()
        self._last_reply = text
        return Turn(text, Action.SPEAK)

    def _consent_already_in_last_reply(self) -> bool:
        consent = self._consent_prompt().strip().lower()
        if not consent:
            return False
        return consent in self._last_reply.strip().lower()

    def _escalate(self) -> Turn:
        """Move forward when we would repeat the same line again."""
        if not self._pitch_confirmed:
            if self._consent_misses == 0:
                self._consent_misses += 1
                # Pitch already ends with the consent question — do not repeat it verbatim.
                if self._consent_already_in_last_reply():
                    return self._speak_new(self._short_prompt)
                return self._speak_new(self._consent_prompt())
            return self._speak_new(self._short_prompt)

        questions = self._active_questions()
        if not questions or self._qualify_idx == 0:
            return Turn("Sorry, could you repeat that?", Action.SPEAK)
        current = questions[self._qualify_idx - 1]
        self._unclear_at_qualify += 1
        misses = self._unclear_at_qualify
        if misses > self.max_question_retries:
            return self._give_up_on_question()
        if self._is_age_like(current):
            # Spoken numbers are the hardest thing for phone STT — switch to yes/no.
            if not self._age_fallback_asked:
                self._age_fallback_asked = True
                return self._speak_new(self._age_fallback_question(current))
            return self._speak_new(self._age_fallback_retry(current))
        if misses == 1:
            return self._speak_new(current)
        rule = self._rule(current)
        if rule and rule.is_open:
            return self._speak_new(self.didnt_catch_line(current))
        return self._speak_new("Sorry — could you say yes or no?")

    @staticmethod
    def didnt_catch_line(question: str) -> str:
        q = question.strip()
        return f"{_DIDNT_CATCH} {q if q.endswith('?') else q + '?'}"

    def _handle_open_answer(self, utterance: str) -> Turn | None:
        """Free-form answers: "one of these options" or a custom AI-checked condition."""
        question = self._current_question()
        rule = self._rule(question)
        if rule is None:
            return None
        if rule.require == "one_of":
            if _option_match(utterance, rule.options) and not _has_qualify_negation(utterance):
                return self._answered("pass")
            condition = "Pass only if the answer is one of: " + ", ".join(rule.options)
        else:
            condition = rule.condition
        verdict = None
        if self.check_condition is not None:
            try:
                verdict = (self.check_condition(question, condition, utterance) or "").lower()
            except Exception:  # noqa: BLE001 — never let the model break the call
                verdict = None
        if verdict == "pass":
            return self._answered("pass")
        if verdict == "fail":
            return self._answered("fail")
        if self.check_condition is None:
            # No AI available: an option list can still fail on a clear "no";
            # a custom condition can't be judged here, so the closer checks it.
            if rule.require == "one_of" and _is_bare_no(utterance):
                return self._answered("fail")
            if rule.require == "custom" and len(_clean(utterance).split()) >= 1:
                return self._answered("unknown")
        return None

    def _give_up_on_question(self) -> Turn:
        """Retries used up: hand a likely lead to a human, otherwise move on.

        An unclear answer never fails a required-answer rule — the closer checks it.
        """
        self._unclear_at_qualify = 0
        self._age_fallback_asked = False
        if self._positives > 0 and self._failed_rules == 0:
            # Already said yes to something (e.g. Part A/B) — a closer sorts out the rest.
            self.state = State.TRANSFER
            return Turn(self.script.transfer_line, Action.TRANSFER)
        return self._next_qualifier()

    def _current_question(self) -> str:
        questions = self._active_questions()
        if not self._pitch_confirmed or self._qualify_idx == 0 or not questions:
            return ""
        return questions[self._qualify_idx - 1]

    def _effective_question(self) -> str:
        current = self._current_question()
        if current and self._is_age_like(current) and self._age_fallback_asked:
            return self._age_fallback_question(current)
        return current

    # --- per-question rules (dashboard "Required answer") ----------------------
    def _rule(self, question: str | None = None):
        return self.script.rule_for(question if question is not None else self._current_question())

    def _is_age_like(self, question: str) -> bool:
        rule = self._rule(question)
        return _is_age_question(question) or bool(rule and rule.is_age)

    def _age_threshold(self, question: str) -> int:
        rule = self._rule(question)
        if rule and rule.require == "min_age" and rule.min_age:
            return rule.min_age
        if rule and rule.require == "max_age" and rule.max_age:
            return rule.max_age
        return 65

    def _age_fallback_question(self, question: str) -> str:
        rule = self._rule(question)
        n = self._age_threshold(question)
        if rule and rule.require == "max_age":
            return f"Are you {n} or younger?"
        return f"Are you {n} or older?"

    def _age_fallback_retry(self, question: str) -> str:
        return f"Sorry — {self._age_fallback_question(question).lower()} Just yes or no is fine."

    def _answered(self, kind: str, age: int | None = None) -> Turn:
        """Record the answer to the current question, apply its rule, move on.

        kind: "yes" | "no" | "age". For age questions answered via the yes/no
        fallback ("Are you 65 or older?") pass "yes"/"no".
        """
        question = self._current_question()
        rule = self._rule(question)
        threshold = self._age_threshold(question) if question else 65
        if kind == "unknown":
            # Couldn't judge (e.g. no AI) — never fails a rule; closer checks it.
            return self._next_qualifier()
        if kind in ("pass", "fail"):
            passed = kind == "pass"
        elif kind == "age" and age is not None:
            if rule and rule.require == "max_age":
                passed = age <= threshold
            else:
                passed = age >= threshold
        elif rule and rule.is_age:
            passed = kind == "yes"  # yes/no to "Are you N or older/younger?"
        elif rule and rule.require == "no":
            passed = kind == "no"
        elif rule and rule.require == "yes":
            passed = kind == "yes"
        elif question and self._is_age_like(question):
            passed = kind == "yes"
        else:
            passed = kind == "yes"

        if passed:
            self._positives += 1
        if rule and rule.is_strict and not passed:
            self._failed_rules += 1
            if rule.on_fail == "end":
                self.state = State.END
                return Turn(self.script.disqualified_line, Action.HANGUP)
        return self._next_qualifier()

    def _interpret(self, utterance: str) -> Turn | None:
        """Ask the model to read an unclear qualify answer. None = still unclear."""
        if self.interpret_answer is None or self.state != State.QUALIFY:
            return None
        question = self._effective_question()
        if not question:
            return None
        try:
            result = self.interpret_answer(question, utterance) or {}
        except Exception:  # noqa: BLE001 — never let the model break the call
            return None
        answer = str(result.get("answer") or "").lower()
        age = result.get("age")
        if answer == "opt_out":
            return self._opt_out()
        if self._is_age_like(self._current_question()):
            if isinstance(age, (int, float)) and 18 <= int(age) <= 120:
                return self._answered("age", int(age))
            if self._age_fallback_asked and answer in ("yes", "no"):
                return self._answered(answer)
            return None
        if answer in ("yes", "no"):
            return self._answered(answer)
        return None

    def _opt_out(self) -> Turn:
        self.state = State.END
        return Turn(self.script.dnc_line, Action.HANGUP, disposition="DNC")

    def _pitch_consent_question(self) -> str:
        pitch = prepare_for_speech(self.script.pitch)
        if pitch:
            sentences = [s.strip() for s in pitch.replace("!", ".").split(".") if s.strip()]
            for sentence in reversed(sentences):
                if "?" in sentence:
                    return sentence if sentence.endswith("?") else f"{sentence}?"
        return self._short_prompt

    def _respond_offscript_pitch(self, utterance: str) -> Turn | None:
        turn = self._respond_offscript(utterance)
        if not turn or self.state != State.PITCH:
            return turn
        # Speak KB only; consent question follows after playback (keeps Telnyx stream stable).
        question = self._pitch_consent_question()
        if question.strip().lower() not in turn.reply.strip().lower():
            self._queue_followup(question)
        return turn

    def _respond_offscript_pre_consent(self, utterance: str) -> Turn | None:
        turn = self._respond_offscript(utterance)
        if not turn:
            return None
        question = self._pitch_consent_question()
        if question.strip().lower() not in turn.reply.strip().lower():
            follow = (
                self._short_prompt
                if turn.reply.strip().endswith("?")
                or _matches_phrase(
                    turn.reply.lower(),
                    (
                        "fair enough",
                        "thirty-second check",
                        "30-second check",
                        "quick check",
                        "quick moment",
                    ),
                )
                else question
            )
            self._queue_followup(follow)
        return turn

    def _respond_offscript_qualify(self, utterance: str) -> Turn | None:
        turn = self._respond_offscript(utterance)
        if not turn or not self._pitch_confirmed or self._qualify_idx == 0:
            return turn
        questions = self._active_questions()
        current = questions[self._qualify_idx - 1]
        if current.strip().lower() not in turn.reply.strip().lower():
            self._queue_followup(current)
        return turn

    def _respond_offscript(self, utterance: str) -> Turn | None:
        answer = self._try_offscript(utterance)
        if not answer or answer == self._last_reply:
            return None
        # Never leave the script for callback scheduling mid-pitch / pre-consent.
        if (
            (self.state == State.PITCH or (self.state == State.QUALIFY and not self._pitch_confirmed))
            and _is_schedule_kb_reply(answer)
        ):
            return None
        if self.state == State.PITCH:
            self._pitch_kb_answers += 1
        elif self.state == State.QUALIFY and not self._pitch_confirmed:
            self._answered_kb_pre_consent = True
        return self._speak_new(answer)

    def joined_pitch_reply_preview(self) -> str:
        """Text spoken after greeting ack — does not mutate FSM state (for PCM pre-warm)."""
        body, embedded = self._pitch_statement_and_first_question()
        medicare = _looks_like_medicare_script(self.script)
        questions = list(self.script.qualifying_questions)

        if embedded:
            short_ask = len(embedded.split()) <= 3
            consent_ask = _is_consent_question(embedded) or short_ask
            matches_first = bool(
                questions
                and (
                    embedded.lower()[:28] in questions[0].lower()
                    or questions[0].lower()[:28] in embedded.lower()
                )
            )
            in_qualify = any(
                embedded.lower()[:28] in q.lower() or q.lower()[:28] in embedded.lower()
                for q in questions
            )
            if consent_ask or matches_first:
                return body.strip()
            if not in_qualify:
                questions.insert(0, embedded)

        questions = _ensure_part_a_first(questions, medicare=medicare)
        if questions:
            first = questions[0]
            if not first.endswith("?"):
                first = f"{first}?"
            if first.lower() not in body.lower():
                return f"{body.rstrip(' .!?')}. {first}".strip()
            return (body if body else first).strip()
        return body.strip()

    def _pitch_statement_and_first_question(self) -> tuple[str, str]:
        """Split pitch into spoken lead + optional trailing question from the pitch text."""
        pitch = prepare_for_speech(self.script.pitch)
        body = pitch
        embedded = ""
        if "?" in pitch:
            candidate = self._pitch_consent_question()
            if candidate and candidate.strip().lower() in pitch.lower():
                embedded = candidate.strip()
                pos = pitch.lower().rfind(embedded.lower())
                if pos >= 0:
                    stripped = pitch[:pos].strip().rstrip(".—-,; ")
                    if stripped:
                        body = stripped
        if embedded and not embedded.endswith("?"):
            embedded = f"{embedded}?"
        return body or pitch, embedded

    def _deliver_pitch(self) -> Turn:
        self._pitch_kb_answers = 0
        self.state = State.QUALIFY
        self._answered_kb_pre_consent = False
        self._consent_misses = 0
        body, embedded = self._pitch_statement_and_first_question()
        medicare = _looks_like_medicare_script(self.script)
        questions = list(self.script.qualifying_questions)

        if embedded:
            short_ask = len(embedded.split()) <= 3
            consent_ask = _is_consent_question(embedded) or short_ask
            matches_first = bool(
                questions
                and (
                    embedded.lower()[:28] in questions[0].lower()
                    or questions[0].lower()[:28] in embedded.lower()
                )
            )
            in_qualify = any(
                embedded.lower()[:28] in q.lower() or q.lower()[:28] in embedded.lower()
                for q in questions
            )
            if consent_ask or matches_first:
                # "moment?" / pitch re-asks Q1 — wait for yes, then first qualify.
                questions = _ensure_part_a_first(questions, medicare=medicare)
                self._questions = questions
                self._pitch_confirmed = False
                self._qualify_idx = 0
                self._queue_followup(embedded)
                turn = self._speak_new(body)
                self._last_reply = f"{body} {embedded}".strip()
                return turn
            if not in_qualify:
                # Part A/B lived only in pitch — become real Q1.
                questions.insert(0, embedded)

        questions = _ensure_part_a_first(questions, medicare=medicare)
        # Speak pitch lead + Part A/B (Q1) in ONE turn. Caller "yes" answers Part A
        # and advances to age — bare yes must flush after playback (see pipeline).
        self._questions = questions
        self._pitch_confirmed = True
        if questions:
            first = questions[0]
            if not first.endswith("?"):
                first = f"{first}?"
            self._qualify_idx = 1
            if first.lower() not in body.lower():
                lead = body.rstrip(" .!?")
                return self._speak_new(f"{lead}. {first}".strip())
            return self._speak_new(body if body else first)
        self._qualify_idx = 0
        return self._speak_new(body)

    def _objection_reply(self, utterance: str) -> str:
        if self.answer_offscript is not None:
            reply = self.answer_offscript(utterance, "objection").strip()
            if reply:
                return reply
        return (
            "I totally get that — it's just a quick eligibility check. "
            "Takes about thirty seconds, fair enough?"
        )

    def open(self) -> Turn:
        self.state = State.PITCH
        return self._speak_new(self.script.greeting)

    def waiting_for_answer(self) -> bool:
        """True when the bot has asked something and the caller owes a reply."""
        return self.state == State.QUALIFY

    def silence_prompt_text(self) -> str:
        """What we re-ask after silence: the open question (or consent), prefixed."""
        question = self._effective_question()
        if not question and self.state == State.QUALIFY and not self._pitch_confirmed:
            question = self._pitch_consent_question()
        question = (question or "").strip()
        if question and not question.endswith("?"):
            question = f"{question}?"
        return f"{_STILL_THERE} {question}".strip()

    def handle_silence(self) -> Turn:
        """Caller said nothing for a while after a question.

        First time: gently check they're there and repeat the question.
        Second time: end politely so the lead can be called back (status NA).
        """
        self._silence_prompts += 1
        if self._silence_prompts == 1:
            return self._speak_new(self.silence_prompt_text())
        self.state = State.END
        return Turn(self.script.no_answer_line, Action.HANGUP, disposition="NA")

    def handle(self, utterance: str) -> Turn:
        self._silence_prompts = 0
        if _is_opt_out(utterance):
            return self._opt_out()

        intent = self.classify(utterance, self.state.value)

        # Free-form questions with a "one of…" or custom rule are judged by meaning.
        current_open = self._current_question()
        open_rule = self._rule(current_open) if current_open else None
        if (
            open_rule is not None
            and open_rule.is_open
            and self.state == State.QUALIFY
            and not (intent == Intent.NEGATIVE and not _is_bare_no(utterance))
            and not self._kb_only_answer(utterance)
        ):
            turn = self._handle_open_answer(utterance)
            return turn if turn is not None else self._escalate()

        # A bare "no" mid-qualify is usually an ANSWER, not a refusal.
        if intent == Intent.NEGATIVE and _is_bare_no(utterance):
            current = self._current_question()
            if current and not _is_part_a_question(current):
                if self._is_age_like(current) and not self._age_fallback_asked:
                    return self._escalate()  # "no" isn't an age -> ask "65 or older?"
                return self._answered("no")  # answered no (incl. "not 65 or older")

        if intent == Intent.NEGATIVE:
            self._negatives += 1
            if self._negatives >= 2:
                self.state = State.END
                return Turn(self.script.not_interested_line, Action.HANGUP)
            reply = self._objection_reply(utterance)
            turn = self._speak_new(reply)
            # Soft no — re-ask the current qualify question (Part A/B, age, …).
            if self.state == State.QUALIFY and self._qualify_idx > 0:
                questions = self._active_questions()
                current = questions[self._qualify_idx - 1]
                if current.strip().lower() not in reply.lower():
                    self._queue_followup(current)
            elif self.state == State.QUALIFY and not self._pitch_confirmed:
                question = self._pitch_consent_question()
                if question and question.strip().lower() not in reply.lower():
                    self._queue_followup(
                        question if question.endswith("?") else f"{question}?"
                    )
            return turn

        is_question = intent == Intent.QUESTION or bool(self._kb_only_answer(utterance))

        if self.state == State.PITCH:
            if not self._greeting_playback_done:
                return Turn("", Action.SPEAK)
            if _is_farewell_only(utterance):
                return Turn("", Action.SPEAK)
            if is_question:
                if self._pitch_kb_answers >= self._max_pitch_kb_answers:
                    return self._deliver_pitch()
                turn = self._respond_offscript_pitch(utterance)
                if turn:
                    return turn
                # No KB hit — keep the script moving (do not escalate into consent).
                return self._deliver_pitch()
            if _is_greeting_ack_only(utterance):
                return self._deliver_pitch()
            return self._deliver_pitch()

        if self.state == State.QUALIFY:
            if not self._pitch_confirmed:
                # Any affirmative after the pitch counts as consent — thank you, yes, sure, etc.
                if intent == Intent.POSITIVE or _is_consent(utterance):
                    self._pitch_confirmed = True
                    self._consent_misses = 0
                    self._answered_kb_pre_consent = False
                    return self._next_qualifier()
                if is_question:
                    turn = self._respond_offscript_pre_consent(utterance)
                    if turn:
                        return turn
                return self._escalate()

            # Age numbers first — KB triggers like "I am" / "years old" must not loop.
            if self._qualify_idx > 0:
                current_q = self._active_questions()[self._qualify_idx - 1]
                if self._is_age_like(current_q):
                    spoken_age = _extract_age_years(utterance)
                    if spoken_age is not None:
                        return self._answered("age", spoken_age)
                    if self._age_fallback_asked and _is_qualify_yes(utterance):
                        return self._answered("yes")
                    interpreted = self._interpret(utterance)
                    if interpreted is not None:
                        return interpreted
                    # Bare "I am" / preamble — wait for the number, don't skip the question.
                    u = utterance.strip().lower().rstrip(".!?")
                    if u in {"i am", "im", "i m", "i'm"}:
                        return self._escalate()
                    # "okay" / "go ahead" are consent words — never skip age for them.
                    return self._escalate()

                if _is_decisions_question(current_q):
                    # Stale age from the prior question must not advance decisions.
                    if _extract_age_years(utterance) is not None:
                        return self._escalate()
                    if _has_qualify_negation(utterance):
                        return self._escalate()

                # Part A/B / yes-no qualifies: answer the script before any KB
                # ("Yes, I have" must not hit "already have benefits").
                if _is_qualify_yes(utterance):
                    return self._answered("yes")

            if self._kb_only_answer(utterance):
                turn = self._respond_offscript_qualify(utterance)
                if turn:
                    return turn

            if is_question:
                turn = self._respond_offscript_qualify(utterance)
                if turn:
                    return turn
                return self._escalate()

            if _is_qualify_yes(utterance):
                return self._answered("yes")

            interpreted = self._interpret(utterance)
            if interpreted is not None:
                return interpreted
            return self._escalate()

        if self.state == State.TRANSFER:
            return Turn(self.script.transfer_line, Action.TRANSFER)

        return Turn("Sorry, could you repeat that?", Action.SPEAK)

    def _next_qualifier(self) -> Turn:
        self._unclear_at_qualify = 0
        self._age_fallback_asked = False
        questions = self._active_questions()
        if self._qualify_idx < len(questions):
            q = questions[self._qualify_idx]
            self._qualify_idx += 1
            return self._speak_new(q)

        if self.script.has_strict_rules:
            # Required answers set in the dashboard decide (unclear answers pass).
            qualified = self._failed_rules == 0
        else:
            qualified = self._positives >= max(1, len(questions) // 2 + len(questions) % 2)
        if qualified:
            self.state = State.TRANSFER
            return Turn(self.script.transfer_line, Action.TRANSFER)

        self.state = State.END
        if self._failed_rules:
            # Answered everything but missed a required answer — not a refusal.
            return Turn(self.script.disqualified_line, Action.HANGUP)
        return Turn(self.script.not_interested_line, Action.HANGUP)
