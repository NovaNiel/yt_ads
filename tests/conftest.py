"""Shared pytest fixtures for youtube-ads-agent unit and integration tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.database import create_engine_and_sessionmaker
from app.models import Base


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    """Provide isolated Settings configured for tests."""
    token_file = tmp_path / "token.json"
    token_file.write_text('{"token": "dummy", "refresh_token": "dummy"}', encoding="utf-8")

    return Settings(
        gemini_api_key="test-gemini-key",
        youtube_channel_id="UC_MY_CHANNEL_1234567890",
        google_credentials_path=str(tmp_path / "credentials.json"),
        google_token_path=str(token_file),
        media_kit_url="https://drive.google.com/file/d/mediakit/view",
        channel_name="DevTech Lab",
        channel_niche="Backend, Python, AI engineering & SaaS",
        channel_language="ru",
        ad_formats_pricing="Pre-roll — 1200$; Mid-roll — 1800$",
        sender_name="Алексей",
        sender_role="Автор канала",
        telegram_bot_token="123456:TEST_BOT_TOKEN",
        telegram_admin_id=999888777,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        competitor_channels="@comp1, @comp2",
        max_daily_emails=2,
        followup_delay_days=4,
        email_min_delay_minutes=5,
        email_max_delay_minutes=15,
        min_relevance_score=7,
        timezone="UTC",
        web_research_enabled=True,
        web_research_topics="SaaS, DevTools",
        web_research_max_brands_per_run=5,
        portal_public_base_url="https://stats.example.com",
        portal_token_ttl_days=30,
        portal_max_ai_questions=2,
        portal_notify_cooldown_hours=12,
    )


@pytest_asyncio.fixture
async def db_session_factory(
    tmp_path: Path,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Create a fresh SQLite async database and return its sessionmaker."""
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'unit.db'}"
    engine, factory = create_engine_and_sessionmaker(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield factory
    finally:
        await engine.dispose()
