from __future__ import annotations

import json
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, Field
import os

from .models import KnowledgeEntry

_AGENT_ROOT = Path(__file__).resolve().parent.parent
_REPO_ROOT = _AGENT_ROOT.parent
for _env_path in (
    _REPO_ROOT / ".env.local",
    _REPO_ROOT / "dashboard" / ".env.local",
    _AGENT_ROOT / ".env",
    _AGENT_ROOT / ".env.local",
):
    if _env_path.exists():
        # Keep env vars already set by the fleet supervisor (e.g. FLEET_WORKER_MEDIA_PORT).
        load_dotenv(_env_path, override=False)


class QuestionRule(BaseModel):
    """What answer a qualifying question needs (set per question in the dashboard).

    require:
      "any"      – any answer is fine (default; legacy majority-of-yes decides)
      "yes"      – caller must say yes        (e.g. "Do you have Part A and B?")
      "no"       – caller must say no         (e.g. "Are you on Medicaid?")
      "min_age"  – age must be >= min_age     (e.g. 65+)
      "max_age"  – age must be <= max_age
      "one_of"   – answer must mention one of ``options`` (e.g. Texas, Florida)
      "custom"   – ``condition`` in plain English, checked by the AI model
                   (e.g. "Pass if they have a Medicare Advantage plan")
    on_fail:
      "end"      – end the call politely as soon as the answer fails
      "continue" – finish the questions, then don't transfer
    An unclear answer (retries used up) never fails a rule — the closer checks it.
    """

    require: str = "any"
    min_age: int | None = None
    max_age: int | None = None
    options: list[str] = Field(default_factory=list)
    condition: str = ""
    on_fail: str = "end"

    @classmethod
    def parse(cls, raw: object) -> "QuestionRule":
        if not isinstance(raw, dict):
            return cls()
        require = str(raw.get("require") or "any").strip().lower()
        if require not in {"any", "yes", "no", "min_age", "max_age", "one_of", "custom"}:
            require = "any"
        on_fail = str(raw.get("on_fail") or "end").strip().lower()
        if on_fail not in {"end", "continue"}:
            on_fail = "end"

        def _age(value: object) -> int | None:
            try:
                age = int(value)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return None
            return age if 18 <= age <= 120 else None

        raw_options = raw.get("options") or []
        if isinstance(raw_options, str):
            raw_options = raw_options.split(",")
        options = [str(o).strip() for o in raw_options if str(o).strip()][:30]
        condition = str(raw.get("condition") or "").strip()[:500]
        # A free-text rule with nothing to check is the same as "any answer".
        if (require == "one_of" and not options) or (require == "custom" and not condition):
            require = "any"
        return cls(
            require=require,
            min_age=_age(raw.get("min_age")),
            max_age=_age(raw.get("max_age")),
            options=options if require == "one_of" else [],
            condition=condition if require == "custom" else "",
            on_fail=on_fail,
        )

    @property
    def is_strict(self) -> bool:
        return self.require != "any"

    @property
    def is_age(self) -> bool:
        return self.require in {"min_age", "max_age"}

    @property
    def is_open(self) -> bool:
        """Free-form answer (not yes/no or age): one_of / custom."""
        return self.require in {"one_of", "custom"}


class ScriptConfig(BaseModel):
    """A campaign's fronter script. Loaded per call from the dashboard/DB in production."""

    # Dashboard → campaign → Voice (voice_samples.id). None = the GPU's default voice.
    # Comes from the campaigns.voice_id column, not script_json.
    voice_id: str | None = None

    greeting: str = "Hi, this is Alex calling on a recorded line. How are you today?"
    pitch: str = (
        "Great — I'll be quick. We help homeowners cut their electricity bill with no upfront cost. "
        "Do you currently own your home?"
    )
    qualifying_questions: list[str] = Field(
        default_factory=lambda: [
            "Do you own your home?",
            "Is your average monthly electric bill over 100 dollars?",
        ]
    )
    transfer_line: str = "Perfect — let me connect you with a specialist right now, one moment."
    not_interested_line: str = "No problem at all, thanks for your time. Have a great day!"
    # Caller went silent twice after a question (disposition NA -> can be recalled).
    no_answer_line: str = "Sounds like I caught you at a bad time. I'll try you another day. Take care!"
    # Spoken only when the caller explicitly asks not to be called (disposition DNC).
    dnc_line: str = "Understood — I'll take your number off our list. Have a good day."
    transfer_preset: str | None = None
    transfer_closer_user: str | None = None
    transfer_closer_name: str | None = None
    knowledge_base: list[KnowledgeEntry] = Field(default_factory=list)
    # Same order as qualifying_questions (dashboard saves them together).
    question_rules: list[QuestionRule] = Field(default_factory=list)
    # Spoken when a required answer fails (e.g. under the minimum age).
    disqualified_line: str = (
        "Thanks so much for your time — it looks like this one isn't a fit for you "
        "right now. Have a great day!"
    )

    def rule_for(self, question: str) -> QuestionRule | None:
        """Rule for a question by its text (the bot may re-order or add Part A/B)."""
        key = " ".join((question or "").lower().split()).rstrip("?")
        for text, rule in zip(self.qualifying_questions, self.question_rules):
            if " ".join(text.lower().split()).rstrip("?") == key:
                return rule
        return None

    @property
    def has_strict_rules(self) -> bool:
        return any(rule.is_strict for rule in self.question_rules)

    @classmethod
    def from_script_json(cls, data: dict) -> "ScriptConfig":
        """Build from dashboard `campaigns.script_json`."""
        from .knowledge import parse_knowledge_base

        raw_questions = data.get("qualifying_questions") or []
        raw_rules = data.get("question_rules") or []
        questions: list[str] = []
        rules: list[QuestionRule] = []
        if isinstance(raw_questions, list):
            for i, q in enumerate(raw_questions):
                text = str(q).strip()
                if not text:
                    continue
                questions.append(text)
                rule_raw = raw_rules[i] if isinstance(raw_rules, list) and i < len(raw_rules) else None
                rules.append(QuestionRule.parse(rule_raw))
        return cls(
            greeting=str(data.get("greeting", "")).strip(),
            pitch=str(data.get("pitch", "")).strip(),
            qualifying_questions=questions,
            transfer_line=str(
                data.get("transfer_line") or "Perfect — let me connect you with a specialist right now, one moment."
            ),
            not_interested_line=str(
                data.get("not_interested_line") or "No problem at all, thanks for your time. Have a great day!"
            ),
            no_answer_line=str(
                data.get("no_answer_line")
                or "Sounds like I caught you at a bad time. I'll try you another day. Take care!"
            ),
            dnc_line=str(
                data.get("dnc_line")
                or "Understood — I'll take your number off our list. Have a good day."
            ),
            transfer_preset=data.get("transfer_preset"),
            transfer_closer_user=data.get("transfer_closer_user"),
            transfer_closer_name=data.get("transfer_closer_name"),
            knowledge_base=parse_knowledge_base(data.get("knowledge_base")),
            question_rules=rules,
            disqualified_line=str(
                data.get("disqualified_line")
                or "Thanks so much for your time — it looks like this one isn't a fit "
                "for you right now. Have a great day!"
            ),
        )

    @classmethod
    def load(cls, path: str | None = None) -> "ScriptConfig":
        if path and Path(path).exists():
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
            if "greeting" in raw:
                return cls.from_script_json(raw)
            return cls(**raw)
        return cls()


class Settings(BaseModel):
    # managed = Deepgram + Fish. chatterbox = Whisper + Chatterbox (GPU). gpu = Whisper + Piper.
    voice_backend: str = Field(
        default_factory=lambda: os.getenv("VOICE_BACKEND", "managed").strip().lower()
    )

    deepgram_api_key: str = Field(default_factory=lambda: os.getenv("DEEPGRAM_API_KEY", ""))
    google_api_key: str = Field(default_factory=lambda: os.getenv("GOOGLE_API_KEY", ""))
    fish_api_key: str = Field(default_factory=lambda: os.getenv("FISH_AUDIO_API_KEY", ""))
    fish_model: str = Field(default_factory=lambda: os.getenv("FISH_AUDIO_MODEL", "s1"))
    fish_reference_id: str = Field(default_factory=lambda: os.getenv("FISH_AUDIO_REFERENCE_ID", ""))
    gemini_model: str = Field(default_factory=lambda: os.getenv("GEMINI_MODEL", "gemini-2.5-flash-lite"))

    whisper_model: str = Field(
        default_factory=lambda: os.getenv("WHISPER_MODEL", "distil-large-v2")
    )
    whisper_device: str = Field(default_factory=lambda: os.getenv("WHISPER_DEVICE", "auto"))
    whisper_compute_type: str = Field(
        default_factory=lambda: os.getenv("WHISPER_COMPUTE_TYPE", "int8_float16")
    )

    piper_exe: str = Field(default_factory=lambda: os.getenv("PIPER_EXE", ""))
    piper_model: str = Field(default_factory=lambda: os.getenv("PIPER_MODEL", ""))
    piper_speaker: int = Field(
        default_factory=lambda: int(os.getenv("PIPER_SPEAKER", "0") or "0")
    )

    chatterbox_reference_audio: str = Field(
        default_factory=lambda: os.getenv("CHATTERBOX_REFERENCE_AUDIO", "")
    )
    chatterbox_device: str = Field(
        default_factory=lambda: os.getenv("CHATTERBOX_DEVICE", "auto")
    )
    chatterbox_exaggeration: float = Field(
        default_factory=lambda: float(os.getenv("CHATTERBOX_EXAGGERATION", "0.35") or "0.35")
    )
    chatterbox_cfg_weight: float = Field(
        default_factory=lambda: float(os.getenv("CHATTERBOX_CFG_WEIGHT", "0.5") or "0.5")
    )
    chatterbox_norm_loudness: bool = Field(
        default_factory=lambda: os.getenv("CHATTERBOX_NORM_LOUDNESS", "true").strip().lower()
        in ("1", "true", "yes")
    )

    speech_max_words: int = Field(
        default_factory=lambda: int(os.getenv("SPEECH_MAX_WORDS", "14") or "14")
    )
    speech_pause_min_ms: int = Field(
        default_factory=lambda: int(os.getenv("SPEECH_PAUSE_MIN_MS", "400") or "400")
    )
    speech_pause_max_ms: int = Field(
        default_factory=lambda: int(os.getenv("SPEECH_PAUSE_MAX_MS", "700") or "700")
    )

    # Phone/PSTN — shorter pauses + slightly longer phrases (sounds like live speech, not bullet points)
    telephony_speech_max_words: int = Field(
        default_factory=lambda: int(os.getenv("TELEPHONY_SPEECH_MAX_WORDS", "16") or "16")
    )
    telephony_pause_min_ms: int = Field(
        default_factory=lambda: int(os.getenv("TELEPHONY_PAUSE_MIN_MS", "120") or "120")
    )
    telephony_pause_max_ms: int = Field(
        default_factory=lambda: int(os.getenv("TELEPHONY_PAUSE_MAX_MS", "220") or "220")
    )
    telephony_chatterbox_exaggeration: float = Field(
        default_factory=lambda: float(os.getenv("TELEPHONY_CHATTERBOX_EXAGGERATION", "0.6") or "0.6")
    )
    telephony_chatterbox_cfg_weight: float = Field(
        default_factory=lambda: float(os.getenv("TELEPHONY_CHATTERBOX_CFG_WEIGHT", "0.32") or "0.32")
    )
    telephony_single_utterance: bool = Field(
        default_factory=lambda: os.getenv("TELEPHONY_SINGLE_UTTERANCE", "true").strip().lower()
        in ("1", "true", "yes")
    )
    telephony_utterance_max_words: int = Field(
        default_factory=lambda: int(os.getenv("TELEPHONY_UTTERANCE_MAX_WORDS", "40") or "40")
    )
    telephony_greeting_single_chunk: bool = Field(
        default_factory=lambda: os.getenv("TELEPHONY_GREETING_SINGLE_CHUNK", "true").strip().lower()
        in ("1", "true", "yes")
    )
    telephony_greeting_startup_timeout_s: float = Field(
        default_factory=lambda: float(
            os.getenv("TELEPHONY_GREETING_STARTUP_TIMEOUT_S", "30") or "30"
        )
    )
    # Turn-taking latency (seconds) — lower = snappier; too low brings back echo/false STT.
    telephony_post_playback_listen_s: float = Field(
        default_factory=lambda: float(
            os.getenv("TELEPHONY_POST_PLAYBACK_LISTEN_S", "0.22") or "0.22"
        )
    )
    telephony_caller_flush_delay_s: float = Field(
        default_factory=lambda: float(
            os.getenv("TELEPHONY_CALLER_FLUSH_DELAY_S", "0.22") or "0.22"
        )
    )
    telephony_vad_stop_secs: float = Field(
        default_factory=lambda: float(os.getenv("TELEPHONY_VAD_STOP_SECS", "0.45") or "0.45")
    )
    telephony_echo_tail_s: float = Field(
        default_factory=lambda: float(os.getenv("TELEPHONY_ECHO_TAIL_S", "0.42") or "0.42")
    )

    vicidial_base_url: str = Field(default_factory=lambda: os.getenv("VICIDIAL_BASE_URL", ""))
    vicidial_user: str = Field(default_factory=lambda: os.getenv("VICIDIAL_API_USER", ""))
    vicidial_pass: str = Field(default_factory=lambda: os.getenv("VICIDIAL_API_PASS", ""))
    vicidial_transfer_preset: str = Field(
        default_factory=lambda: os.getenv("VICIDIAL_TRANSFER_PRESET", "CLOSER")
    )

    host: str = Field(default_factory=lambda: os.getenv("AGENT_HOST", "0.0.0.0"))
    port: int = Field(default_factory=lambda: int(os.getenv("AGENT_PORT", "8765")))

    twilio_account_sid: str = Field(default_factory=lambda: os.getenv("TWILIO_ACCOUNT_SID", ""))
    twilio_auth_token: str = Field(default_factory=lambda: os.getenv("TWILIO_AUTH_TOKEN", ""))
    twilio_from_number: str = Field(default_factory=lambda: os.getenv("TWILIO_FROM_NUMBER", ""))

    telnyx_api_key: str = Field(default_factory=lambda: os.getenv("TELNYX_API_KEY", ""))
    telnyx_account_sid: str = Field(default_factory=lambda: os.getenv("TELNYX_ACCOUNT_SID", ""))
    telnyx_application_sid: str = Field(
        default_factory=lambda: os.getenv("TELNYX_APPLICATION_SID", "")
    )
    telnyx_phone_number: str = Field(default_factory=lambda: os.getenv("TELNYX_PHONE_NUMBER", ""))

    # Public HTTPS URL (ngrok/cloudflare tunnel) — telephony webhooks cannot reach localhost
    local_server_url: str = Field(default_factory=lambda: os.getenv("LOCAL_SERVER_URL", ""))

    daily_api_key: str = Field(default_factory=lambda: os.getenv("DAILY_API_KEY", ""))

    supabase_url: str = Field(
        default_factory=lambda: os.getenv("SUPABASE_URL")
        or os.getenv("NEXT_PUBLIC_SUPABASE_URL", "")
    )
    supabase_service_role_key: str = Field(
        default_factory=lambda: os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
    )


settings = Settings()
