"""Runtime configuration from environment variables or a local .env file."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

Sensitivity = Literal["low", "high"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="BBV_", extra="ignore")

    gemini_api_key: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("GEMINI_API_KEY", "BBV_GEMINI_API_KEY"),
    )
    # Vertex AI (Google Cloud billing, service-account auth on Cloud Run) or the
    # Gemini Developer API (API key from AI Studio).
    use_vertex: bool = False
    gcp_project: str = ""
    gcp_location: str = "us-central1"

    live_model: str = "gemini-3.8-live"
    voice: str = "Kore"

    # Server-side voice activity detection (Gemini Live). See docs/noise-pipeline.md.
    # LOW start sensitivity: background chatter is less likely to open a turn.
    # LOW end sensitivity + longer silence: owners pause mid-sentence ("do kilo... aur...").
    vad_start_sensitivity: Sensitivity = "low"
    vad_end_sensitivity: Sensitivity = "low"
    vad_prefix_padding_ms: int = Field(default=300, ge=0, le=2000)
    vad_silence_ms: int = Field(default=800, ge=100, le=5000)

    shop_name: str = "Bill Buddy Kirana"
    shop_upi_id: str = ""  # optional, added to payment reminders, e.g. sharmakirana@okaxis

    database_path: Path = Path("data/shop.db")
    timezone: str = "Asia/Kolkata"

    # Protects GCP credits on a public URL: a shared code, a cap on parallel
    # voice sessions and a maximum length for each one.
    access_code: SecretStr = SecretStr("")
    # Optional owner PIN. When set, sessions without it are "counter staff":
    # their out-of-policy requests go to the owner's approval queue.
    owner_pin: SecretStr = SecretStr("")
    # Review mode: the login screen fills in the access code and owner PIN so
    # judges can start with one click. This makes the access code public, so
    # keep it off except during a review window.
    demo_login: bool = False
    max_sessions: int = Field(default=3, ge=1)
    max_session_seconds: int = Field(default=600, ge=30)
    # Close a session after this much silence. Gemini re-bills the whole
    # conversation each turn, so one short session per customer is far cheaper
    # than one long session all day (eval/unit_economics.py).
    idle_close_seconds: int = Field(default=45, ge=10)

    # Cost model (docs/business-case.md). Gemini 3.8 Live paid-tier rates; the
    # exchange rate is an assumption, set it to today's rate.
    price_audio_in_per_min_usd: float = 0.005
    price_audio_out_per_min_usd: float = 0.018
    usd_to_inr: float = 88.0

    @property
    def gemini_enabled(self) -> bool:
        if self.use_vertex:
            return bool(self.gcp_project)
        return bool(self.gemini_api_key.get_secret_value().strip())


@lru_cache
def get_settings() -> Settings:
    return Settings()
