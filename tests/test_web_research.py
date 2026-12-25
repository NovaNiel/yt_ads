"""Tests for Open-Web AI Brand Discovery Agent (WebResearchAgentService)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.models import (
    Advertiser,
    AdvertiserStatus,
    ChannelSnapshot,
    DiscoverySource,
)
from app.schemas import (
    LeadQualification,
    PitchOutput,
    WebDiscoveredBrand,
    WebDiscoveredBrands,
)
from app.services.gemini_agent import GeminiAgentService
from app.services.pipeline import PipelineService
from app.services.web_research_agent import (
    WebResearchAgentService,
    extract_brand_domain,
)


def test_extract_brand_domain_rejects_media_and_socials() -> None:
    assert extract_brand_domain("https://techcrunch.com/2026/12/ai-startup") is None
    assert extract_brand_domain("https://www.producthunt.com/posts/cooltool") is None
    assert extract_brand_domain("https://t.me/channel") is None
    assert extract_brand_domain("https://www.jetbrains.com/space/?utm_source=x") == "jetbrains.com"


@pytest.mark.asyncio
async def test_gemini_two_step_grounded_search_and_parse(test_settings: Settings) -> None:
    search_resp = SimpleNamespace(
        text="1. Supabase (https://supabase.com) запустила новые инструменты для Python.",
        candidates=[
            SimpleNamespace(
                grounding_metadata=SimpleNamespace(
                    grounding_chunks=[
                        SimpleNamespace(
                            web=SimpleNamespace(uri="https://supabase.com/blog", title="Supabase Blog")
                        )
                    ]
                )
            )
        ],
    )
    parsed_brands = WebDiscoveredBrands(
        brands=[
            WebDiscoveredBrand(
                brand_name="Supabase",
                website_url="https://supabase.com/?utm_source=google",
                contact_email=None,
                product_summary="Open-source Postgres & BaaS platform",
                sponsorship_signal="Активно развивает DevRel и интеграции",
                source_url="https://supabase.com/blog",
            )
        ]
    )
    parse_resp = SimpleNamespace(parsed=parsed_brands, text=parsed_brands.model_dump_json())

    fake_client = MagicMock()
    fake_client.aio.models.generate_content = AsyncMock(side_effect=[search_resp, parse_resp])
    agent = GeminiAgentService(test_settings, client=fake_client)

    raw_text, sources = await agent.run_grounded_web_research("Find DevTools sponsors")
    assert "Supabase" in raw_text
    assert sources == [{"uri": "https://supabase.com/blog", "title": "Supabase Blog"}]

    # Step 1 config must include GoogleSearch tool and NO response_schema
    step1_cfg = fake_client.aio.models.generate_content.await_args_list[0].kwargs["config"]
    assert step1_cfg.tools is not None
    assert step1_cfg.response_schema is None

    structured = await agent.parse_web_research_brands(raw_text, sources)
    assert len(structured.brands) == 1
    assert structured.brands[0].brand_name == "Supabase"

    # Step 2 config must enforce WebDiscoveredBrands response_schema without search tools
    step2_cfg = fake_client.aio.models.generate_content.await_args_list[1].kwargs["config"]
    assert step2_cfg.response_schema is WebDiscoveredBrands


@pytest.mark.asyncio
async def test_web_research_discover_brands_verifies_crawls_and_deduplicates(
    test_settings: Settings,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    def _http_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "deadbrand.invalid":
            raise httpx.ConnectError("DNS failure", request=request)
        if request.url.host == "freshdevtools.io":
            if request.method == "HEAD":
                return httpx.Response(status_code=200)
            if request.url.path == "/contacts":
                return httpx.Response(
                    status_code=200,
                    headers={"Content-Type": "text/html"},
                    text="<p>Marketing & YouTube: ads@freshdevtools.io</p>",
                )
            return httpx.Response(status_code=200, text="<html>Home</html>")
        return httpx.Response(status_code=404)

    http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_http_handler),
        follow_redirects=True,
    )

    fake_gemini = MagicMock()
    fake_gemini.run_grounded_web_research = AsyncMock(
        return_value=("Raw findings", [{"uri": "https://freshdevtools.io/blog", "title": "News"}])
    )
    fake_gemini.parse_web_research_brands = AsyncMock(
        return_value=WebDiscoveredBrands(
            brands=[
                WebDiscoveredBrand(
                    brand_name="ExistingBrand",
                    website_url="https://existing.io",
                    product_summary="Already in DB",
                    sponsorship_signal="Launch",
                ),
                WebDiscoveredBrand(
                    brand_name="TechCrunch",
                    website_url="https://techcrunch.com/article",
                    product_summary="News site",
                    sponsorship_signal="News",
                ),
                WebDiscoveredBrand(
                    brand_name="DeadBrand",
                    website_url="https://deadbrand.invalid",
                    product_summary="Unreachable domain",
                    sponsorship_signal="None",
                ),
                WebDiscoveredBrand(
                    brand_name="FreshDevTools",
                    website_url="https://freshdevtools.io/?utm_source=search",
                    contact_email=None,
                    product_summary="CI/CD ускоритель для Python и Docker",
                    sponsorship_signal="Ищут Creator Partnerships Manager",
                    source_url="https://freshdevtools.io/blog",
                ),
            ]
        )
    )

    fake_scraper = MagicMock()
    fake_scraper.find_contact_email_on_website = AsyncMock(return_value="ads@freshdevtools.io")

    web_agent = WebResearchAgentService(
        settings=test_settings,
        gemini_agent=fake_gemini,
        lead_scraper=fake_scraper,
        http_client=http_client,
    )

    async with db_session_factory() as session:
        session.add(
            Advertiser(
                brand_name="ExistingBrand",
                domain="existing.io",
                status=AdvertiserStatus.IN_PROGRESS.value,
            )
        )
        snap = ChannelSnapshot(
            subscribers=75000,
            avg_views_10=14000,
            demographics_json={"period_28d": {"top_countries": [{"country": "RU"}]}},
            top_videos_json=[],
        )
        session.add(snap)
        await session.commit()

        found = await web_agent.discover_brands(session, snap, custom_query="DevOps tools")
        assert len(found) == 1
        assert found[0].brand_name == "FreshDevTools"
        assert found[0].domain == "freshdevtools.io"
        assert found[0].contact_email == "ads@freshdevtools.io"
        assert found[0].discovery_source == DiscoverySource.WEB_RESEARCH.value
        assert "Creator Partnerships Manager" in (found[0].research_evidence or "")

    await http_client.aclose()


@pytest.mark.asyncio
async def test_pipeline_run_web_research_and_outreach(
    test_settings: Settings,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with db_session_factory() as session:
        snap = ChannelSnapshot(
            subscribers=60000,
            avg_views_10=12000,
            demographics_json={},
            top_videos_json=[{"url": "https://www.youtube.com/watch?v=vid1", "title": "CI/CD"}],
        )
        session.add(snap)
        await session.commit()

    yt_stats = MagicMock()
    yt_stats.ensure_fresh_snapshot = AsyncMock(return_value=snap)
    lead_scraper = MagicMock()
    gmail = MagicMock()
    bot = MagicMock()
    bot.send_message = AsyncMock(return_value=MagicMock(message_id=888))

    gemini = MagicMock()
    gemini.qualify_lead = AsyncMock(
        return_value=LeadQualification(is_relevant=True, relevance_score=9)
    )
    gemini.generate_pitch = AsyncMock(
        return_value=PitchOutput(
            subject="Партнерство с FreshDevTools",
            body_html="<p>Питч</p>",
            matched_video_url="https://www.youtube.com/watch?v=vid1",
            reasoning="Релевантный SaaS.",
        )
    )

    async def _fake_discover(session: AsyncSession, snapshot: ChannelSnapshot, custom_query=None):
        adv = Advertiser(
            brand_name="FreshDevTools",
            domain="freshdevtools.io",
            contact_email="ads@freshdevtools.io",
            discovery_source=DiscoverySource.WEB_RESEARCH.value,
            research_evidence="Сигнал: Запуск v2",
            status=AdvertiserStatus.NEW.value,
        )
        session.add(adv)
        await session.commit()
        await session.refresh(adv)
        return [adv]

    web_agent = MagicMock()
    web_agent.discover_brands = AsyncMock(side_effect=_fake_discover)

    pipeline = PipelineService(
        settings=test_settings,
        session_factory=db_session_factory,
        youtube_stats=yt_stats,
        lead_scraper=lead_scraper,
        gemini_agent=gemini,
        gmail_sender=gmail,
        bot=bot,
        web_research_agent=web_agent,
    )

    res = await pipeline.run_web_research_and_outreach(custom_query="CI/CD")
    assert res == {"scraped": 1, "qualified": 1, "rejected": 0, "pitches_created": 1}

    async with db_session_factory() as session:
        adv = (await session.execute(select(Advertiser))).scalar_one()
        assert adv.status == AdvertiserStatus.QUALIFIED.value
        assert adv.discovery_source == DiscoverySource.WEB_RESEARCH.value
