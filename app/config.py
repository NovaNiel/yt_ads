"""Application configuration via pydantic-settings."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables and .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Gemini API
    gemini_api_key: str = ""
    gemini_extraction_model: str = "gemini-2.5-flash"
    gemini_pitch_model: str = "gemini-2.5-flash"

    # Google OAuth & YouTube Channel
    youtube_channel_id: str = ""
    google_credentials_path: str = "/app/secrets/credentials.json"
    google_token_path: str = "/app/secrets/token.json"
    media_kit_url: str = ""

    # Channel profile & pricing for AI prompts
    channel_name: str = "My YouTube Channel"
    channel_niche: str = "Tech, programming, AI & SaaS tools"
    channel_language: str = "ru"
    ad_formats_pricing: str = (
        "Pre-roll (до 60 сек) — 1200$; "
        "Mid-roll (60-90 сек, нативная интеграция) — 1800$; "
        "Эксклюзивный выпуск — 3500$"
    )
    sender_name: str = "Channel Manager"
    sender_role: str = "Продюсер рекламных интеграций"

    # Telegram Bot (HITL)
    telegram_bot_token: str = ""
    telegram_admin_id: int = 0

    # Database
    postgres_user: str = "ads_agent"
    postgres_password: str = "secret_password"
    postgres_db: str = "youtube_ads"
    database_url: str = "postgresql+asyncpg://ads_agent:secret_password@db:5432/youtube_ads"

    # Pipeline & anti-spam settings
    # Stored as comma-separated string so pydantic-settings never attempts JSON parsing on CSV env values.
    competitor_channels: str = ""
    max_daily_emails: int = Field(default=10, ge=1)
    followup_delay_days: int = Field(default=4, ge=1)
    email_min_delay_minutes: int = Field(default=5, ge=0)
    email_max_delay_minutes: int = Field(default=15, ge=0)
    min_relevance_score: int = Field(default=7, ge=1, le=10)

    # Scheduler & runtime
    stats_cron: str = "0 8 * * 1"
    leads_cron: str = "0 10 * * *"
    replies_check_interval_hours: int = Field(default=6, ge=1)
    send_queue_interval_minutes: int = Field(default=1, ge=1)
    timezone: str = "UTC"
    log_level: str = "INFO"
    app_mode: str = "all"

    # Open-Web AI Brand Discovery (OSINT)
    web_research_enabled: bool = True
    gemini_research_model: str = "gemini-2.5-flash"
    web_research_cron: str = "0 11 * * 2,5"
    web_research_topics: str = ""
    web_research_max_brands_per_run: int = Field(default=10, ge=1, le=50)

    # Scoped Live Media Kit Portal
    portal_public_base_url: str = ""
    portal_port: int = Field(default=8000, ge=1, le=65535)
    portal_token_ttl_days: int = Field(default=30, ge=1, le=365)
    portal_default_scopes: str = (
        "overview,geography,demographics,case_studies,pricing,calculator,ai_assistant"
    )
    portal_max_ai_questions: int = Field(default=15, ge=0, le=100)
    portal_notify_cooldown_hours: int = Field(default=12, ge=0)

    @property
    def competitor_channels_list(self) -> list[str]:
        """Parse comma-separated competitor identifiers into a clean list."""
        if not self.competitor_channels:
            return []
        return [
            item.strip()
            for item in self.competitor_channels.split(",")
            if item.strip()
        ]

    @property
    def web_research_topics_list(self) -> list[str]:
        """Parse comma-separated web research topics/verticals into a clean list."""
        if not self.web_research_topics:
            return []
        return [
            item.strip()
            for item in self.web_research_topics.split(",")
            if item.strip()
        ]

    @property
    def portal_default_scopes_list(self) -> list[str]:
        """Parse comma-separated default portal scopes validated against allowlist."""
        allowed = {
            "overview",
            "geography",
            "demographics",
            "case_studies",
            "pricing",
            "calculator",
            "ai_assistant",
        }
        if not self.portal_default_scopes:
            return ["overview"]
        parsed: list[str] = []
        for raw in self.portal_default_scopes.split(","):
            item = raw.strip().lower()
            if item in allowed and item not in parsed:
                parsed.append(item)
        return parsed or ["overview"]

    @property
    def prompts_dir(self) -> Path:
        """Directory containing system prompt templates."""
        return Path(__file__).resolve().parent / "prompts"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
