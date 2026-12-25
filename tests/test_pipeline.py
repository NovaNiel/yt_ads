"""End-to-end integration tests for PipelineService (discovery, HITL, anti-spam, follow-ups)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.models import (
    Advertiser,
    AdvertiserStatus,
    ChannelSnapshot,
    EmailStatus,
    OutreachEmail,
)
from app.schemas import (
    DraftEmailResult,
    FollowUpOutput,
    LeadQualification,
    PitchOutput,
    SentEmailResult,
    ThreadReplyStatus,
)
from app.services.pipeline import PipelineService


def _build_pipeline(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[PipelineService, MagicMock, MagicMock, MagicMock, MagicMock]:
    yt_stats = MagicMock()
    lead_scraper = MagicMock()
    gemini = MagicMock()
    gmail = MagicMock()
    bot = MagicMock()
    bot.send_message = AsyncMock(return_value=MagicMock(message_id=777))

    pipeline = PipelineService(
        settings=settings,
        session_factory=session_factory,
        youtube_stats=yt_stats,
        lead_scraper=lead_scraper,
        gemini_agent=gemini,
        gmail_sender=gmail,
        bot=bot,
    )
    return pipeline, yt_stats, lead_scraper, gemini, gmail


@pytest.mark.asyncio
async def test_discovery_qualifies_and_creates_pitch(
    test_settings: Settings,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    pipeline, yt_stats, lead_scraper, gemini, _ = _build_pipeline(
        test_settings,
        db_session_factory,
    )

    async with db_session_factory() as session:
        snap = ChannelSnapshot(
            subscribers=50000,
            avg_views_10=10000,
            demographics_json={},
            top_videos_json=[{"url": "https://www.youtube.com/watch?v=1", "title": "Python"}],
        )
        adv_good = Advertiser(
            brand_name="GoodBrand",
            domain="good.io",
            contact_email="pr@good.io",
            status=AdvertiserStatus.NEW.value,
        )
        adv_bad = Advertiser(
            brand_name="BadBrand",
            domain="bad.io",
            contact_email="pr@bad.io",
            status=AdvertiserStatus.NEW.value,
        )
        session.add_all([snap, adv_good, adv_bad])
        await session.commit()

        yt_stats.ensure_fresh_snapshot = AsyncMock(return_value=snap)
        lead_scraper.scrape_all_competitors = AsyncMock(return_value=[adv_good, adv_bad])

    gemini.qualify_lead = AsyncMock(
        side_effect=[
            LeadQualification(is_relevant=True, relevance_score=8, rejection_reason=None),
            LeadQualification(is_relevant=False, relevance_score=4, rejection_reason="Нецелевая ниша"),
        ]
    )
    gemini.generate_pitch = AsyncMock(
        return_value=PitchOutput(
            subject="Партнерство с GoodBrand",
            body_html="<p>Питч для GoodBrand</p>",
            matched_video_url="https://www.youtube.com/watch?v=1",
            reasoning="Подходит по аудитории.",
        )
    )

    summary = await pipeline.run_lead_discovery_and_outreach()
    assert summary == {"scraped": 2, "qualified": 1, "rejected": 1, "pitches_created": 1}

    async with db_session_factory() as session:
        advs = (await session.execute(select(Advertiser).order_by(Advertiser.id))).scalars().all()
        assert advs[0].status == AdvertiserStatus.QUALIFIED.value
        assert advs[1].status == AdvertiserStatus.REJECTED.value
        emails = (await session.execute(select(OutreachEmail))).scalars().all()
        assert len(emails) == 1
        assert emails[0].status == EmailStatus.PENDING_APPROVAL.value
        assert emails[0].telegram_message_id == 777


@pytest.mark.asyncio
async def test_approve_anti_spam_spacing_and_daily_cap(
    test_settings: Settings,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    pipeline, _, _, _, gmail = _build_pipeline(test_settings, db_session_factory)
    gmail.send_email = AsyncMock(
        return_value=SentEmailResult(
            gmail_message_id="m1",
            gmail_thread_id="t1",
            rfc_message_id="<rfc1@gmail.com>",
        )
    )

    async with db_session_factory() as session:
        adv1 = Advertiser(brand_name="B1", domain="b1.io", contact_email="a@b1.io")
        adv2 = Advertiser(brand_name="B2", domain="b2.io", contact_email="a@b2.io")
        adv3 = Advertiser(brand_name="B3", domain="b3.io", contact_email="a@b3.io")
        session.add_all([adv1, adv2, adv3])
        await session.flush()

        e1 = OutreachEmail(advertiser_id=adv1.id, step=1, subject="S1", body_html="<p>1</p>")
        e2 = OutreachEmail(advertiser_id=adv2.id, step=1, subject="S2", body_html="<p>2</p>")
        e3 = OutreachEmail(advertiser_id=adv3.id, step=1, subject="S3", body_html="<p>3</p>")
        session.add_all([e1, e2, e3])
        await session.commit()
        ids = (e1.id, e2.id, e3.id)

    # First approval sends immediately
    r1 = await pipeline.approve_email(ids[0])
    assert r1.outcome == "sent"

    # Second approval within 5-15 min cooldown gets queued for today (max_daily_emails=2)
    r2 = await pipeline.approve_email(ids[1])
    assert r2.outcome == "queued"
    assert r2.scheduled_send_at is not None

    # Third approval exceeds max_daily_emails=2 -> rolled over to tomorrow
    r3 = await pipeline.approve_email(ids[2])
    assert r3.outcome == "queued"
    assert r3.scheduled_send_at is not None
    assert r3.scheduled_send_at.date() > datetime.now(timezone.utc).date()


@pytest.mark.asyncio
async def test_reply_cancels_followup_and_creates_followup_after_delay(
    test_settings: Settings,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    pipeline, yt_stats, _, gemini, gmail = _build_pipeline(test_settings, db_session_factory)
    yt_stats.get_latest_snapshot = AsyncMock(return_value=None)

    past = datetime.now(timezone.utc) - timedelta(days=5)
    async with db_session_factory() as session:
        adv_replied = Advertiser(
            brand_name="RepliedCo",
            domain="replied.io",
            contact_email="pr@replied.io",
            status=AdvertiserStatus.IN_PROGRESS.value,
        )
        adv_silent = Advertiser(
            brand_name="SilentCo",
            domain="silent.io",
            contact_email="pr@silent.io",
            status=AdvertiserStatus.IN_PROGRESS.value,
        )
        session.add_all([adv_replied, adv_silent])
        await session.flush()

        e_replied = OutreachEmail(
            advertiser_id=adv_replied.id,
            step=1,
            subject="Hello RepliedCo",
            body_html="<p>1</p>",
            gmail_thread_id="thread_replied",
            status=EmailStatus.SENT.value,
            sent_at=past,
            next_followup_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        e_silent = OutreachEmail(
            advertiser_id=adv_silent.id,
            step=1,
            subject="Hello SilentCo",
            body_html="<p>2</p>",
            gmail_thread_id="thread_silent",
            status=EmailStatus.SENT.value,
            sent_at=past,
            next_followup_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        session.add_all([e_replied, e_silent])
        await session.commit()

    gmail.check_thread_reply = AsyncMock(
        side_effect=lambda tid: ThreadReplyStatus(
            thread_id=tid,
            has_reply=(tid == "thread_replied"),
            reply_from="pr@replied.io" if tid == "thread_replied" else None,
            reply_snippet="Давайте обсудим!",
        )
    )
    gemini.generate_followup = AsyncMock(
        return_value=FollowUpOutput(
            subject="Re: Hello SilentCo",
            body_html="<p>Короткий follow-up</p>",
            reasoning="Прошло 4 дня без ответа.",
        )
    )

    res = await pipeline.run_reply_check_and_followups()
    assert res == {"threads_checked": 2, "replies_found": 1, "followups_created": 1}

    async with db_session_factory() as session:
        replied_row = (
            await session.execute(select(Advertiser).where(Advertiser.domain == "replied.io"))
        ).scalar_one()
        assert replied_row.status == AdvertiserStatus.REPLIED.value

        silent_emails = (
            await session.execute(
                select(OutreachEmail)
                .join(Advertiser)
                .where(Advertiser.domain == "silent.io")
                .order_by(OutreachEmail.step)
            )
        ).scalars().all()
        assert len(silent_emails) == 2
        assert silent_emails[0].next_followup_at is None
        assert silent_emails[1].step == 2
        assert silent_emails[1].status == EmailStatus.PENDING_APPROVAL.value
        assert silent_emails[1].gmail_thread_id == "thread_silent"


@pytest.mark.asyncio
async def test_draft_and_reject_email(
    test_settings: Settings,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    pipeline, _, _, _, gmail = _build_pipeline(test_settings, db_session_factory)
    gmail.create_draft = AsyncMock(
        return_value=DraftEmailResult(gmail_draft_id="dr_123", gmail_thread_id="th_123")
    )

    async with db_session_factory() as session:
        adv1 = Advertiser(brand_name="D1", domain="d1.io", contact_email="a@d1.io")
        adv2 = Advertiser(brand_name="D2", domain="d2.io", contact_email="a@d2.io")
        session.add_all([adv1, adv2])
        await session.flush()
        e1 = OutreachEmail(advertiser_id=adv1.id, step=1, subject="S1", body_html="<p>1</p>")
        e2 = OutreachEmail(advertiser_id=adv2.id, step=1, subject="S2", body_html="<p>2</p>")
        session.add_all([e1, e2])
        await session.commit()
        e1_id, e2_id = e1.id, e2.id

    draft_res = await pipeline.draft_email(e1_id)
    assert draft_res.outcome == "drafted"

    rej_ok = await pipeline.reject_email(e2_id)
    assert rej_ok is True

    async with db_session_factory() as session:
        row1 = await session.get(OutreachEmail, e1_id)
        row2 = await session.get(OutreachEmail, e2_id)
        assert row1 is not None and row1.status == EmailStatus.DRAFTED.value
        assert row1.gmail_draft_id == "dr_123"
        assert row2 is not None and row2.status == EmailStatus.CANCELLED.value
