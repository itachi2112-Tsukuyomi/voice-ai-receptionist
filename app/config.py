from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Public https URL Twilio reaches this server on (e.g. an ngrok URL). Used to
    # build the wss:// media-stream URL and to check Twilio request signatures.
    public_base_url: str = "https://example.ngrok.app"

    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    validate_twilio_signature: bool = True
    # If set, transfer_to_staff dials this number; otherwise the agent offers a callback.
    staff_phone_number: str = ""

    deepgram_api_key: str = ""
    deepgram_model: str = "nova-3"
    # "multi" = Hindi/English code-switching on nova-3. Use "hi" or "en-IN" to pin one language.
    deepgram_language: str = "multi"
    endpointing_ms: int = 300
    utterance_end_ms: int = 1000

    llm_model: str = "claude-opus-5-5"
    llm_effort: Literal["low", "medium", "high", "xhigh", "max"] = "low"
    llm_fallbacks: Literal["default", "off"] = "default"

    # Google Calendar + Text-to-Speech use GOOGLE_APPLICATION_CREDENTIALS (a service account).
    google_calendar_id: str = "primary"
    tts_voice_hi: str = "hi-IN-Neural2-A"
    tts_voice_en: str = "en-IN-Neural2-A"
    tts_speaking_rate: float = 1.05

    redis_url: str = "redis://localhost:6379/0"
    clinic_config: Path = ROOT / "clinic.json"

    # streaming: speak each sentence as soon as it is ready (the default).
    # batch: wait for the full reply, synthesise it in one go, then play it.
    # batch exists so you can measure what streaming saves.
    pipeline_mode: Literal["streaming", "batch"] = "streaming"


@dataclass(frozen=True)
class Clinic:
    name: str
    doctor: str
    address: str
    timezone: str
    appointment_minutes: int
    booking_window_days: int
    hours: dict[str, list[tuple[str, str]]]  # "mon" -> [("10:00", "13:00"), ...]
    services: list[str]

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @classmethod
    def load(cls, path: Path) -> "Clinic":
        data = json.loads(path.read_text())
        data["hours"] = {d: [tuple(span) for span in spans] for d, spans in data["hours"].items()}
        return cls(**data)


@lru_cache
def get_settings() -> Settings:
    return Settings()
