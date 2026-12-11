"""Gemini helper for off-script caller questions (used after KB lookup misses)."""

from __future__ import annotations

from loguru import logger

from .config import settings

DEFAULT_KNOWLEDGE = """
who_is_this: Sarah from ABC Benefits, a licensed Medicare benefits provider.
is_this_a_scam: This is a legitimate call. It may be recorded for quality assurance.
how_much: The licensed specialist can go over exact numbers after I connect you.
not_interested: Understood. I will remove your number. Have a great day.
call_me_back: Sure — what time works best for you tomorrow?
"""

FALLBACK_REPLY = "Let me connect you with a specialist who can answer that."

# Spoken on live PSTN when KB misses — must stay short and pre-cacheable (no Gemini wait).
TELEPHONY_KB_MISS_REPLY = (
    "I'm not sure on that one — a licensed specialist can help. "
    "Can we finish this quick eligibility check first?"
)

GEMINI_TIMEOUT_SECS = 4.0


def generate_gemini_reply(
    question: str,
    context: str = "",
    knowledge: str = "",
    *,
    timeout_secs: float = GEMINI_TIMEOUT_SECS,
) -> str:
    """Return a short spoken reply using Gemini, grounded on the campaign knowledge base."""
    if not settings.google_api_key:
        return FALLBACK_REPLY

    try:
        import google.generativeai as genai
    except ImportError:
        logger.warning("google-generativeai not installed; using fallback off-script reply")
        return FALLBACK_REPLY

    genai.configure(api_key=settings.google_api_key)
    model = genai.GenerativeModel(settings.gemini_model)

    knowledge_block = (knowledge or DEFAULT_KNOWLEDGE).strip()
    prompt = f"""You are Sarah, a calm US Medicare outbound fronter on a live phone call.

Reply rules (strict):
- Spoken conversation only — never written or formal tone
- ONE short sentence per idea (max 14 words)
- Soft, helpful tone — not pushy or salesy
- Qualify gently; clarity over completeness
- Use ONLY facts from the knowledge base below
- Do NOT invent prices, guarantees, or plan details
- If KB does not cover it, offer a licensed specialist on transfer

Objection handling (stay brief):
- "Not interested" -> acknowledge, one soft question or polite exit
- "Is this a scam?" -> reassure with legitimacy, no defensiveness
- "How much?" -> specialist explains after quick qualification
- "Call me back" -> ask for a good time, one sentence

CURRENT SCRIPT STEP: {context}

KNOWLEDGE BASE:
{knowledge_block}

CALLER SAID: {question}

YOUR SPOKEN REPLY (one or two short sentences max):"""

    def _call() -> str:
        response = model.generate_content(prompt)
        reply = (response.text or "").strip()
        if reply:
            from .speech_renderer import prepare_for_speech

            reply = prepare_for_speech(reply)
        return reply or FALLBACK_REPLY

    try:
        from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(_call)
            return future.result(timeout=timeout_secs)
    except FuturesTimeout:
        logger.warning(f"Gemini timed out after {timeout_secs}s — using fallback")
        return FALLBACK_REPLY
    except Exception as exc:  # noqa: BLE001
        logger.error(f"Gemini off-script error: {exc}")
        return FALLBACK_REPLY


# --- Qualify answer interpreter (rules miss -> model reads the reply) ----------------

INTERPRET_TIMEOUT_SECS = float(__import__("os").getenv("GEMINI_INTERPRET_TIMEOUT_S", "1.5") or "1.5")


def interpret_enabled() -> bool:
    import os

    flag = os.getenv("GEMINI_INTERPRET_ENABLED", "true").strip().lower()
    return bool(settings.google_api_key) and flag in ("1", "true", "yes")


def _parse_interpretation(raw: str) -> dict | None:
    import json
    import re

    text = (raw or "").strip()
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return None
    answer = str(data.get("answer") or "unclear").strip().lower()
    if answer not in {"yes", "no", "unclear", "opt_out", "not_interested"}:
        answer = "unclear"
    age = data.get("age")
    try:
        age = int(age) if age is not None else None
    except (TypeError, ValueError):
        age = None
    if age is not None and not 18 <= age <= 120:
        age = None
    return {"answer": answer, "age": age}


def interpret_qualify_answer(
    question: str,
    utterance: str,
    *,
    timeout_secs: float = INTERPRET_TIMEOUT_SECS,
) -> dict | None:
    """Read a caller's reply to one yes/no or age question. ``None`` on timeout/error.

    Phone speech-to-text often garbles elderly callers ("later o'clock" for "eighty"),
    so the model is told to infer the most likely intended answer, and to say
    "unclear" rather than guess when it can't.
    """
    if not settings.google_api_key:
        return None
    try:
        import google.generativeai as genai
    except ImportError:
        return None

    prompt = f"""A phone bot asked a US senior a qualifying question. The caller's reply was
transcribed by speech-to-text, which often mishears elderly voices and numbers
(e.g. "later o'clock" may be "eighty", "sixty fight" may be "sixty five").

QUESTION: {question}
CALLER (transcribed): {utterance}

Return ONLY JSON: {{"answer": "yes"|"no"|"unclear"|"opt_out"|"not_interested", "age": number|null}}
- "age": the caller's age if they gave one (even misheard), else null.
- "opt_out": only if they clearly ask not to be called / to be removed.
- "not_interested": only for a clear refusal.
- "unclear" if you are not reasonably sure. Never guess yes."""

    def _call() -> dict | None:
        genai.configure(api_key=settings.google_api_key)
        model = genai.GenerativeModel(settings.gemini_model)
        response = model.generate_content(
            prompt,
            generation_config={"temperature": 0, "max_output_tokens": 40},
        )
        return _parse_interpretation(response.text or "")

    try:
        from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout

        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(_call).result(timeout=timeout_secs)
        logger.info(f"Gemini interpret {question[:30]!r} / {utterance[:40]!r} -> {result}")
        return result
    except FuturesTimeout:
        logger.warning(f"Gemini interpret timed out after {timeout_secs}s")
        return None
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Gemini interpret error: {exc}")
        return None


def check_answer_condition(
    question: str,
    condition: str,
    utterance: str,
    *,
    timeout_secs: float = INTERPRET_TIMEOUT_SECS,
) -> str | None:
    """Judge a free-form answer against a campaign's custom rule.

    Returns "pass" | "fail" | "unclear", or None on timeout/error (treated as unclear).
    """
    if not settings.google_api_key:
        return None
    try:
        import google.generativeai as genai
    except ImportError:
        return None

    prompt = f"""A phone bot asked a caller a qualifying question. Speech-to-text may
mishear words, so judge what the caller most likely meant.

QUESTION: {question}
CALLER (transcribed): {utterance}
RULE SET BY THE CALL CENTER: {condition}

Does the caller's answer meet the rule?
Return ONLY JSON: {{"result": "pass"|"fail"|"unclear"}}
- "pass" only if the answer clearly meets the rule.
- "fail" only if the answer clearly does not meet it.
- "unclear" if the answer is off-topic, garbled or you are not reasonably sure."""

    def _call() -> str | None:
        import json
        import re

        genai.configure(api_key=settings.google_api_key)
        model = genai.GenerativeModel(settings.gemini_model)
        response = model.generate_content(
            prompt, generation_config={"temperature": 0, "max_output_tokens": 20}
        )
        match = re.search(r"\{.*\}", response.text or "", re.S)
        if not match:
            return None
        result = str(json.loads(match.group(0)).get("result") or "").strip().lower()
        return result if result in {"pass", "fail", "unclear"} else "unclear"

    try:
        from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout

        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(_call).result(timeout=timeout_secs)
        logger.info(f"Gemini rule check {condition[:40]!r} / {utterance[:40]!r} -> {result}")
        return result
    except FuturesTimeout:
        logger.warning(f"Gemini rule check timed out after {timeout_secs}s")
        return None
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Gemini rule check error: {exc}")
        return None
