"""Tests for Scoped Live Media Kit Access Service and FastAPI Portal."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.models import (
    Advertiser,
    AdvertiserStatus,
    ChannelSnapshot,
    MediaKitAccessToken,
    MediaKitViewEvent,
)
from app.portal import create_portal_app
from app.schemas import LeadQualification, PitchOutput
from app.services.mediakit_access import MediaKitAccessService, normalize_sections
from app.services.pipeline import PipelineService


def test_normalize_sections_filters_unknown_scopes() -> None:
    res = normalize_sections(["overview", "internal_rpm", "PRICING", "overview"])
    assert res == ["overview", "pricing"]
    assert normalize_sections(["unknown"]) == ["overview"]


@pytest.mark.asyncio
async def test_portal_scoping_expiration_revocation_and_ai_quota(
    test_settings: Settings,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fake_gemini = MagicMock()
    fake_gemini.answer_mediakit_question = AsyncMock(
        return_value="Основная география аудитории: RU (65%), KZ (15%)."
    )
    fake_gemini.aclose = AsyncMock()

    fake_bot = MagicMock()
    fake_bot.send_message = AsyncMock(return_value=MagicMock(message_id=501))

    async with db_session_factory() as session:
        snap = ChannelSnapshot(
            subscribers=120000,
            avg_views_10=25000,
            demographics_json={
                "period_28d": {
                    "views": 320000,
                    "average_view_percentage": 51.4,
                    "top_countries": [{"country": "RU", "views": 208000, "share_percent": 65.0}],
                    "gender": {"male": 82.0, "female": 18.0},
                    "age_group": {"age25-34": 54.0},
                },
                "period_90d": {
                    "views": 950000,
                    "average_view_percentage": 49.0,
                    "top_countries": [{"country": "RU", "views": 610000, "share_percent": 64.2}],
                    "gender": {"male": 80.0, "female": 20.0},
                    "age_group": {"age25-34": 52.0},
                },
            },
            top_videos_json=[
                {
                    "video_id": "v1",
                    "title": "Python FastAPI Production",
                    "url": "https://www.youtube.com/watch?v=v1",
                    "views": 31000,
                    "tags": ["internal-secret-tag"],
                    "published_at": "2026-12-01T10:00:00Z",
                }
            ],
        )
        session.add(snap)
        await session.commit()

    access = MediaKitAccessService(test_settings)
    async with db_session_factory() as session:
        # Token 1: strictly scoped ONLY to overview + geography (no demographics, no pricing, no AI)
        tok_limited = await access.create_access_token(
            session=session,
            label="Limited Brand",
            allowed_sections=["overview", "geography"],
            ttl_days=10,
        )
        # Token 2: full access including AI assistant (max_ai_questions=2 in test_settings)
        tok_full = await access.create_access_token(
            session=session,
            label="Full Brand",
            allowed_sections=[
                "overview",
                "geography",
                "demographics",
                "case_studies",
                "pricing",
                "calculator",
                "ai_assistant",
            ],
            ttl_days=10,
        )
        # Token 3: expired
        tok_expired = MediaKitAccessToken(
            token="expired_tok_123",
            label="Expired Brand",
            allowed_sections=["overview"],
            expires_at=datetime.now(timezone.utc) - timedelta(days=1),
            is_revoked=False,
        )
        # Token 4: revoked
        tok_revoked = MediaKitAccessToken(
            token="revoked_tok_123",
            label="Revoked Brand",
            allowed_sections=["overview"],
            expires_at=datetime.now(timezone.utc) + timedelta(days=5),
            is_revoked=True,
        )
        session.add_all([tok_expired, tok_revoked])
        await session.commit()

    portal_app = create_portal_app(
        settings=test_settings,
        session_factory=db_session_factory,
        gemini_agent=fake_gemini,
        bot=fake_bot,
    )

    async with portal_app.router.lifespan_context(portal_app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=portal_app),
            base_url="http://testserver",
        ) as client:
            # 1. Landing page & health check
            landing = await client.get("/")
            assert landing.status_code == 200
            assert "DevTech Lab" in landing.text
            assert "Live Media Kit" in landing.text

            health = await client.get("/health")
            assert health.status_code == 200
            assert health.json() == {"status": "ok"}

            # 2. Unknown / Expired / Revoked checks
            assert (await client.get("/api/kit/nonexistent/stats")).status_code == 404
            assert (await client.get("/api/kit/expired_tok_123/stats")).status_code == 410
            assert (await client.get("/api/kit/revoked_tok_123/stats")).status_code == 410
            assert (await client.get("/kit/expired_tok_123")).status_code == 410

            # 3. Limited token strictly hides disallowed fields & blocks AI endpoint (403)
            limited_stats = await client.get(f"/api/kit/{tok_limited.token}/stats")
            assert limited_stats.status_code == 200
            body = limited_stats.json()
            assert body["overview"]["subscribers"] == 120000
            assert body["period_28d"]["top_countries"][0]["country"] == "RU"
            assert body["period_28d"]["gender"] is None
            assert body["period_28d"]["age_group"] is None
            assert body["case_studies"] is None
            assert body["pricing"] is None
            assert body["calculator_enabled"] is False
            assert body["ai_assistant_enabled"] is False

            ask_denied = await client.post(
                f"/api/kit/{tok_limited.token}/ask",
                json={"question": "Какая у вас цена?"},
            )
            assert ask_denied.status_code == 403

            # 4. Full token HTML view triggers throttled Telegram notification once
            page1 = await client.get(f"/kit/{tok_full.token}")
            assert page1.status_code == 200
            assert "DevTech Lab" in page1.text
            assert "Full Brand" in page1.text
            assert fake_bot.send_message.await_count == 1

            # Immediate second page view increments view_count without spamming Telegram
            page2 = await client.get(f"/kit/{tok_full.token}")
            assert page2.status_code == 200
            assert fake_bot.send_message.await_count == 1

            # 5. Full token stats expose case studies without internal video tags
            full_stats = await client.get(f"/api/kit/{tok_full.token}/stats")
            assert full_stats.status_code == 200
            full_json = full_stats.json()
            assert full_json["pricing"] == test_settings.ad_formats_pricing
            assert full_json["calculator_enabled"] is True
            assert full_json["ai_assistant_enabled"] is True
            assert len(full_json["case_studies"]) == 1
            assert "tags" not in full_json["case_studies"][0]

            # 6. Scoped AI assistant respects portal_max_ai_questions=2
            q1 = await client.post(
                f"/api/kit/{tok_full.token}/ask",
                json={"question": "Какая география аудитории?"},
            )
            assert q1.status_code == 200
            assert q1.json()["remaining_questions"] == 1

            q2 = await client.post(
                f"/api/kit/{tok_full.token}/ask",
                json={"question": "Подходит ли для B2B?"},
            )
            assert q2.status_code == 200
            assert q2.json()["remaining_questions"] == 0

            q3 = await client.post(
                f"/api/kit/{tok_full.token}/ask",
                json={"question": "Третий вопрос сверх лимита"},
            )
            assert q3.status_code == 429

    async with db_session_factory() as session:
        refreshed = await session.get(MediaKitAccessToken, tok_full.id)
        assert refreshed is not None
        assert refreshed.view_count == 2
        assert refreshed.ai_questions_used == 2
        events = (
            await session.execute(
                select(MediaKitViewEvent).where(MediaKitViewEvent.token_id == tok_full.id)
            )
        ).scalars().all()
        assert len(events) >= 4


@pytest.mark.asyncio
async def test_pipeline_mints_personal_mediakit_url_for_pitch(
    test_settings: Settings,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with db_session_factory() as session:
        snap = ChannelSnapshot(
            subscribers=80000,
            avg_views_10=16000,
            demographics_json={},
            top_videos_json=[{"url": "https://www.youtube.com/watch?v=1", "title": "Python"}],
        )
        adv = Advertiser(
            brand_name="ScopedCo",
            domain="scoped.co",
            contact_email="ads@scoped.co",
            status=AdvertiserStatus.NEW.value,
        )
        session.add_all([snap, adv])
        await session.commit()

    yt_stats = MagicMock()
    yt_stats.ensure_fresh_snapshot = AsyncMock(return_value=snap)
    lead_scraper = MagicMock()
    lead_scraper.scrape_all_competitors = AsyncMock(return_value=[adv])
    gmail = MagicMock()
    bot = MagicMock()
    bot.send_message = AsyncMock(return_value=MagicMock(message_id=911))

    gemini = MagicMock()
    gemini.qualify_lead = AsyncMock(
        return_value=LeadQualification(is_relevant=True, relevance_score=8)
    )
    gemini.generate_pitch = AsyncMock(
        return_value=PitchOutput(
            subject="Питч для ScopedCo",
            body_html="<p>Смотрите живую статистику по ссылке.</p>",
            matched_video_url="https://www.youtube.com/watch?v=1",
            reasoning="Отличное совпадение.",
        )
    )

    pipeline = PipelineService(
        settings=test_settings,
        session_factory=db_session_factory,
        youtube_stats=yt_stats,
        lead_scraper=lead_scraper,
        gemini_agent=gemini,
        gmail_sender=gmail,
        bot=bot,
        mediakit_access=MediaKitAccessService(test_settings),
    )

    res = await pipeline.run_lead_discovery_and_outreach()
    assert res["pitches_created"] == 1

    call_kwargs = gemini.generate_pitch.await_args.kwargs
    override_url = call_kwargs["media_kit_url_override"]
    assert override_url is not None
    assert override_url.startswith("https://stats.example.com/kit/")

    # Also verify revocation via pipeline helper
    links = await pipeline.list_mediakit_links()
    assert len(links) == 1
    assert await pipeline.revoke_mediakit_link(links[0].id) is True
    assert await pipeline.list_mediakit_links() == []
