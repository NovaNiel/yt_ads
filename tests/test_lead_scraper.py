"""Tests for Module 2: LeadScraperService."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.models import Advertiser, Competitor, ScrapedVideo
from app.schemas import ExtractedSponsor, ExtractedSponsors
from app.services.lead_scraper import (
    LeadScraperService,
    clean_url,
    extract_and_rank_emails,
    extract_domain,
    has_sponsor_signals,
)


def test_clean_url_strips_utm_and_tracking() -> None:
    raw = "https://www.CoolSaaS.io/landing?utm_source=youtube&utm_medium=video&erid=2Vtzqx9&plan=pro"
    cleaned = clean_url(raw)
    assert cleaned == "https://coolsaas.io/landing?plan=pro"


def test_extract_domain_excludes_socials() -> None:
    assert extract_domain("https://t.me/my_channel") is None
    assert extract_domain("https://www.youtube.com/watch?v=123") is None
    assert extract_domain("https://m.vk.com/club1") is None
    assert extract_domain("https://sub.brand.io/promo") == "sub.brand.io"


def test_has_sponsor_signals() -> None:
    assert has_sponsor_signals("Смотри также мой ТГ https://t.me/creator") is False
    assert has_sponsor_signals("Реклама ООО Бренд erid: 2Vtzqwp123") is True
    assert has_sponsor_signals("Скидка по промокоду DEV20") is True
    assert has_sponsor_signals("Попробуйте облако https://cloudbrand.ru/start") is True


def test_extract_and_rank_emails() -> None:
    html_page = """
    <html><body>
      <a href="mailto:support@brand.io">Support</a>
      <a href="mailto:noreply@brand.io">NoReply</a>
      <p>Для СМИ и рекламы: marketing@brand.io или info@agency.ru</p>
      <img src="logo@2x.png" />
    </body></html>
    """
    best = extract_and_rank_emails(html_page, target_domain="brand.io")
    assert best == "marketing@brand.io"


@pytest.mark.asyncio
async def test_scrape_competitor_dedup_and_crawls_email(
    test_settings: Settings,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    def _http_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "bit.ly":
            return httpx.Response(
                status_code=302,
                headers={"Location": "https://acmesaas.io/?utm_source=yt"},
            )
        if request.url.host == "acmesaas.io" and request.url.path == "/contacts":
            return httpx.Response(
                status_code=200,
                headers={"Content-Type": "text/html"},
                text="<p>Партнерство и реклама: pr@acmesaas.io</p>",
            )
        return httpx.Response(status_code=404)

    http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_http_handler),
        follow_redirects=True,
    )

    fake_auth = MagicMock()
    fake_auth.get_credentials.return_value = MagicMock()

    fake_yt = MagicMock()
    fake_yt.channels.return_value.list.return_value.execute.return_value = {
        "items": [
            {
                "id": "UC_COMP_1",
                "snippet": {"title": "Competitor One"},
                "contentDetails": {"relatedPlaylists": {"uploads": "UU_COMP_1"}},
            }
        ]
    }
    fake_yt.playlistItems.return_value.list.return_value.execute.return_value = {
        "items": [
            {"contentDetails": {"videoId": "v1"}},
            {"contentDetails": {"videoId": "v2"}},
            {"contentDetails": {"videoId": "v3_nosponsor"}},
        ]
    }
    fake_yt.videos.return_value.list.return_value.execute.return_value = {
        "items": [
            {
                "id": "v1",
                "snippet": {
                    "title": "Review 1",
                    "description": "Спонсор выпуска: https://bit.ly/acmesaas erid: abc123",
                },
            },
            {
                "id": "v2",
                "snippet": {
                    "title": "Review 2",
                    "description": "Снова спонсор https://acmesaas.io/?utm_medium=desc",
                },
            },
            {
                "id": "v3_nosponsor",
                "snippet": {
                    "title": "Vlog",
                    "description": "Подписывайтесь на мой канал https://t.me/comp1",
                },
            },
        ]
    }

    fake_gemini = MagicMock()
    fake_gemini.extract_sponsors = AsyncMock(
        side_effect=[
            ExtractedSponsors(
                sponsors=[
                    ExtractedSponsor(
                        brand_name="Acme SaaS",
                        website_url="https://bit.ly/acmesaas",
                        contact_email=None,
                        integration_context="Облачная платформа для автоматизации",
                        erid_token="abc123",
                    )
                ]
            ),
            ExtractedSponsors(
                sponsors=[
                    ExtractedSponsor(
                        brand_name="Acme SaaS",
                        website_url="https://acmesaas.io/?utm_medium=desc",
                        contact_email=None,
                        integration_context="Повторная интеграция",
                    )
                ]
            ),
        ]
    )

    scraper = LeadScraperService(
        settings=test_settings,
        auth_manager=fake_auth,
        gemini_agent=fake_gemini,
        http_client=http_client,
        service_factory=lambda *args: fake_yt,
    )

    async with db_session_factory() as session:
        comp = Competitor(identifier="@comp1")
        session.add(comp)
        await session.commit()
        await session.refresh(comp)

        found = await scraper.scrape_competitor(session, comp)
        assert len(found) == 1
        assert found[0].domain == "acmesaas.io"
        assert found[0].contact_email == "pr@acmesaas.io"

        # Running a second time should skip already-scraped video_ids without calling Gemini
        found_again = await scraper.scrape_competitor(session, comp)
        assert found_again == []
        assert fake_gemini.extract_sponsors.await_count == 2

        advs = (await session.execute(select(Advertiser))).scalars().all()
        vids = (await session.execute(select(ScrapedVideo))).scalars().all()
        assert len(advs) == 1
        assert len(vids) == 3

    await http_client.aclose()
