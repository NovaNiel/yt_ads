"""Tests for Module 3: GeminiAgentService (google-genai Structured Outputs)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import Settings
from app.models import Advertiser, ChannelSnapshot, OutreachEmail
from app.schemas import ExtractedSponsors, FollowUpOutput, LeadQualification, PitchOutput
from app.services.gemini_agent import GeminiAgentService


def _make_mock_client(parsed_or_text: Any) -> MagicMock:
    client = MagicMock()
    if isinstance(parsed_or_text, str):
        resp = SimpleNamespace(parsed=None, text=parsed_or_text)
    else:
        resp = SimpleNamespace(parsed=parsed_or_text, text=parsed_or_text.model_dump_json())
    client.aio.models.generate_content = AsyncMock(return_value=resp)
    client.aio.aclose = AsyncMock()
    return client


@pytest.mark.asyncio
async def test_qualify_lead_structured_output(test_settings: Settings) -> None:
    expected = LeadQualification(
        is_relevant=True,
        relevance_score=9,
        rejection_reason=None,
    )
    client = _make_mock_client(expected)
    agent = GeminiAgentService(test_settings, client=client)

    adv = Advertiser(
        brand_name="CloudHost",
        domain="cloudhost.dev",
        integration_context="Managed Kubernetes hosting",
    )
    snap = ChannelSnapshot(
        subscribers=90000,
        avg_views_10=15000,
        demographics_json={"period_28d": {"views": 180000}},
        top_videos_json=[],
    )

    result = await agent.qualify_lead(adv, snap)
    assert result.is_relevant is True
    assert result.relevance_score == 9
    call_kwargs = client.aio.models.generate_content.await_args.kwargs
    assert call_kwargs["config"].response_schema is LeadQualification
    assert call_kwargs["config"].response_mime_type == "application/json"


@pytest.mark.asyncio
async def test_generate_pitch_guards_against_hallucinated_video_url(
    test_settings: Settings,
) -> None:
    hallucinated_json = PitchOutput(
        subject="Идея нативной интеграции CloudHost на DevTech Lab",
        body_html="<p>Здравствуйте! Предлагаем интеграцию.</p>",
        matched_video_url="https://www.youtube.com/watch?v=FAKE_URL",
        reasoning="Подошёл последний ролик про DevOps.",
    ).model_dump_json()

    client = _make_mock_client(hallucinated_json)
    agent = GeminiAgentService(test_settings, client=client)

    adv = Advertiser(
        brand_name="CloudHost",
        domain="cloudhost.dev",
        contact_email="ads@cloudhost.dev",
        integration_context="Managed Kubernetes hosting",
        relevance_score=9,
    )
    snap = ChannelSnapshot(
        subscribers=90000,
        avg_views_10=15000,
        demographics_json={},
        top_videos_json=[
            {
                "video_id": "real1",
                "title": "Kubernetes in 2026",
                "url": "https://www.youtube.com/watch?v=real1",
                "views": 22000,
                "tags": ["k8s"],
            }
        ],
    )

    pitch = await agent.generate_pitch(adv, snap, feedback="Сделай короче", previous_pitch=OutreachEmail(
        advertiser_id=1, subject="Old", body_html="<p>Old</p>"
    ))
    assert pitch.matched_video_url == "https://www.youtube.com/watch?v=real1"


@pytest.mark.asyncio
async def test_extract_sponsors_empty_description(test_settings: Settings) -> None:
    client = _make_mock_client(ExtractedSponsors(sponsors=[]))
    agent = GeminiAgentService(test_settings, client=client)
    res = await agent.extract_sponsors("Title", "   ")
    assert res.sponsors == []
    client.aio.models.generate_content.assert_not_awaited()


@pytest.mark.asyncio
async def test_generate_followup(test_settings: Settings) -> None:
    expected = FollowUpOutput(
        subject="Re: Идея интеграции",
        body_html="<p>Короткое напоминание по интеграции.</p>",
        reasoning="Вежливое напоминание через 4 дня.",
    )
    client = _make_mock_client(expected)
    agent = GeminiAgentService(test_settings, client=client)
    adv = Advertiser(brand_name="CloudHost", domain="cloudhost.dev")
    primary = OutreachEmail(advertiser_id=1, subject="Идея интеграции", body_html="<p>Hi</p>")
    res = await agent.generate_followup(adv, primary)
    assert res.subject == "Re: Идея интеграции"
