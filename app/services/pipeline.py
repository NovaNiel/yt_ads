"""End-to-end Pipeline Orchestrator: Stats, Lead Discovery, HITL Queue & Follow-ups."""

from __future__ import annotations

import logging
import random
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import Bot
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.models import (
    Advertiser,
    AdvertiserStatus,
    ChannelSnapshot,
    Competitor,
    DiscoverySource,
    EmailStatus,
    MediaKitAccessToken,
    OutreachEmail,
)
from app.services.gemini_agent import GeminiAgentService
from app.services.gmail_sender import GmailSenderService
from app.services.lead_scraper import LeadScraperService
from app.services.mediakit_access import MediaKitAccessService
from app.services.telegram_bot import (
    notify_bounce,
    notify_email_sent,
    notify_reply_received,
    send_pitch_for_approval,
)
from app.services.web_research_agent import WebResearchAgentService
from app.services.youtube_stats import YouTubeStatsService

logger = logging.getLogger(__name__)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _get_zoneinfo(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


@dataclass
class ActionResult:
    """Outcome returned to Telegram bot handlers for approve/draft actions."""

    outcome: str  # sent | queued | drafted | missing_email | not_found | already_processed
    advertiser_id: int | None = None
    scheduled_send_at: datetime | None = None
    detail: str | None = None


class PipelineService:
    """Coordinates analytics collection, lead pipeline, anti-spam queue, and follow-ups."""

    def __init__(
        self,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        youtube_stats: YouTubeStatsService,
        lead_scraper: LeadScraperService,
        gemini_agent: GeminiAgentService,
        gmail_sender: GmailSenderService,
        bot: Bot | None = None,
        web_research_agent: WebResearchAgentService | None = None,
        mediakit_access: MediaKitAccessService | None = None,
    ) -> None:
        self.settings = settings
        self.session_factory = session_factory
        self.youtube_stats = youtube_stats
        self.lead_scraper = lead_scraper
        self.gemini_agent = gemini_agent
        self.gmail_sender = gmail_sender
        self.bot = bot
        self.web_research_agent = web_research_agent
        self.mediakit_access = mediakit_access

    # ------------------------------------------------------------------
    # Analytics & Discovery pipelines
    # ------------------------------------------------------------------

    async def run_stats_collection(self) -> ChannelSnapshot:
        """Collect fresh YouTube analytics snapshot and store it in DB."""
        async with self.session_factory() as session:
            return await self.youtube_stats.collect_and_save_snapshot(session)

    async def get_latest_snapshot(self) -> ChannelSnapshot | None:
        """Fetch latest saved channel snapshot."""
        async with self.session_factory() as session:
            return await self.youtube_stats.get_latest_snapshot(session)

    async def _resolve_personal_mediakit_url(
        self,
        session: AsyncSession,
        advertiser: Advertiser,
    ) -> str | None:
        """Mint or reuse an expiring Live Media Kit link for the advertiser when portal is configured."""
        if self.mediakit_access is None or not self.settings.portal_public_base_url.strip():
            return None
        tok_row = await self.mediakit_access.get_or_create_advertiser_token(
            session=session,
            advertiser=advertiser,
        )
        url = self.mediakit_access.build_portal_url(tok_row.token)
        return url or None

    async def _qualify_and_pitch_new_advertisers(
        self,
        session: AsyncSession,
        snapshot: ChannelSnapshot,
        summary: dict[str, int],
    ) -> None:
        new_advs_res = await session.execute(
            select(Advertiser)
            .where(Advertiser.status == AdvertiserStatus.NEW.value)
            .order_by(Advertiser.id)
        )
        new_advertisers = list(new_advs_res.scalars().all())

        for adv in new_advertisers:
            try:
                qual = await self.gemini_agent.qualify_lead(adv, snapshot)
            except Exception as exc:
                logger.warning("Lead qualification failed for %s: %s", adv.domain, exc)
                continue

            adv.relevance_score = qual.relevance_score
            if not qual.is_relevant or qual.relevance_score < self.settings.min_relevance_score:
                adv.status = AdvertiserStatus.REJECTED.value
                adv.rejection_reason = (
                    qual.rejection_reason
                    or f"Score {qual.relevance_score} below threshold {self.settings.min_relevance_score}."
                )
                await session.commit()
                summary["rejected"] += 1
                continue

            adv.status = AdvertiserStatus.QUALIFIED.value
            await session.commit()
            summary["qualified"] += 1

            personal_kit_url = await self._resolve_personal_mediakit_url(session, adv)

            try:
                pitch = await self.gemini_agent.generate_pitch(
                    adv,
                    snapshot,
                    media_kit_url_override=personal_kit_url,
                )
            except Exception as exc:
                logger.warning("Pitch generation failed for %s: %s", adv.domain, exc)
                continue

            email = OutreachEmail(
                advertiser_id=adv.id,
                step=1,
                subject=pitch.subject[:500],
                body_html=pitch.body_html,
                matched_video_url=pitch.matched_video_url[:512],
                reasoning=pitch.reasoning,
                status=EmailStatus.PENDING_APPROVAL.value,
            )
            session.add(email)
            await session.commit()
            await session.refresh(email)
            summary["pitches_created"] += 1

            if self.bot is not None and self.settings.telegram_admin_id > 0:
                try:
                    tg_msg_id = await send_pitch_for_approval(
                        bot=self.bot,
                        admin_chat_id=self.settings.telegram_admin_id,
                        email=email,
                        advertiser=adv,
                        mediakit_url=personal_kit_url,
                    )
                    email.telegram_message_id = tg_msg_id
                    await session.commit()
                except Exception as exc:
                    logger.warning(
                        "Failed sending Telegram HITL card for email %s: %s",
                        email.id,
                        exc,
                    )

    async def run_lead_discovery_and_outreach(self) -> dict[str, int]:
        """Ensure fresh analytics, scrape competitors, qualify leads, and pitch via Telegram."""
        summary = {
            "scraped": 0,
            "qualified": 0,
            "rejected": 0,
            "pitches_created": 0,
        }

        async with self.session_factory() as session:
            snapshot = await self.youtube_stats.ensure_fresh_snapshot(session)
            newly_scraped = await self.lead_scraper.scrape_all_competitors(session)
            summary["scraped"] = len(newly_scraped)
            await self._qualify_and_pitch_new_advertisers(session, snapshot, summary)

        logger.info("Lead discovery pipeline summary: %s", summary)
        return summary

    async def run_web_research_and_outreach(
        self,
        custom_query: str | None = None,
    ) -> dict[str, int]:
        """Discover prospective advertisers on the open web, qualify them, and generate pitches."""
        if self.web_research_agent is None:
            raise RuntimeError("WebResearchAgentService is not configured.")

        summary = {
            "scraped": 0,
            "qualified": 0,
            "rejected": 0,
            "pitches_created": 0,
        }

        async with self.session_factory() as session:
            snapshot = await self.youtube_stats.ensure_fresh_snapshot(session)
            newly_discovered = await self.web_research_agent.discover_brands(
                session=session,
                snapshot=snapshot,
                custom_query=custom_query,
            )
            summary["scraped"] = len(newly_discovered)
            await self._qualify_and_pitch_new_advertisers(session, snapshot, summary)

        logger.info("Open-web research pipeline summary: %s", summary)
        return summary

    # ------------------------------------------------------------------
    # HITL Approval, Anti-Spam Queue & Gmail Sending
    # ------------------------------------------------------------------

    async def get_pending_email(
        self,
        email_id: int,
    ) -> tuple[OutreachEmail, Advertiser] | None:
        async with self.session_factory() as session:
            email = await session.get(OutreachEmail, email_id)
            if email is None or email.status != EmailStatus.PENDING_APPROVAL.value:
                return None
            adv = await session.get(Advertiser, email.advertiser_id)
            if adv is None:
                return None
            return email, adv

    async def save_telegram_message_id(self, email_id: int, telegram_message_id: int) -> None:
        async with self.session_factory() as session:
            email = await session.get(OutreachEmail, email_id)
            if email is not None:
                email.telegram_message_id = telegram_message_id
                await session.commit()

    async def _get_in_reply_to_for_step(
        self,
        session: AsyncSession,
        email: OutreachEmail,
    ) -> str | None:
        if email.step <= 1:
            return None
        res = await session.execute(
            select(OutreachEmail.rfc_message_id)
            .where(
                OutreachEmail.advertiser_id == email.advertiser_id,
                OutreachEmail.step == 1,
                OutreachEmail.status == EmailStatus.SENT.value,
            )
            .order_by(desc(OutreachEmail.id))
            .limit(1)
        )
        return res.scalar_one_or_none()

    def _day_bounds_utc(self, ref_utc: datetime) -> tuple[datetime, datetime]:
        tz = _get_zoneinfo(self.settings.timezone)
        local_dt = ref_utc.astimezone(tz)
        local_start = datetime.combine(local_dt.date(), time.min, tzinfo=tz)
        local_end = local_start + timedelta(days=1)
        return local_start.astimezone(timezone.utc), local_end.astimezone(timezone.utc)

    async def _compute_next_queue_slot(
        self,
        session: AsyncSession,
        now: datetime,
    ) -> datetime:
        min_delay = self.settings.email_min_delay_minutes
        max_delay = max(min_delay, self.settings.email_max_delay_minutes)
        jitter = random.randint(min_delay, max_delay)

        tz = _get_zoneinfo(self.settings.timezone)
        day_start_utc, day_end_utc = self._day_bounds_utc(now)

        sent_today = (
            await session.execute(
                select(func.count(OutreachEmail.id)).where(
                    OutreachEmail.status == EmailStatus.SENT.value,
                    OutreachEmail.sent_at >= day_start_utc,
                    OutreachEmail.sent_at < day_end_utc,
                )
            )
        ).scalar_one()

        queued_res = await session.execute(
            select(OutreachEmail.scheduled_send_at).where(
                OutreachEmail.status == EmailStatus.APPROVED_QUEUED.value,
                OutreachEmail.scheduled_send_at.is_not(None),
            )
        )
        queued_times = [_ensure_utc(dt) for dt in queued_res.scalars().all() if dt is not None]

        last_sent_raw = (
            await session.execute(
                select(OutreachEmail.sent_at)
                .where(
                    OutreachEmail.status == EmailStatus.SENT.value,
                    OutreachEmail.sent_at.is_not(None),
                )
                .order_by(desc(OutreachEmail.sent_at))
                .limit(1)
            )
        ).scalar_one_or_none()
        last_sent = _ensure_utc(last_sent_raw) if last_sent_raw else None

        queued_today = sum(1 for dt in queued_times if day_start_utc <= dt < day_end_utc)
        anchor = now
        if last_sent and last_sent > anchor:
            anchor = last_sent
        for qt in queued_times:
            if qt > anchor:
                anchor = qt

        if sent_today + queued_today < self.settings.max_daily_emails:
            candidate = anchor + timedelta(minutes=jitter)
            if candidate < day_end_utc:
                return candidate

        # Daily limit reached or spilled over midnight -> schedule into next available day at 09:00 local
        candidate_date = now.astimezone(tz).date() + timedelta(days=1)
        while True:
            d_start_local = datetime.combine(candidate_date, time.min, tzinfo=tz)
            d_end_local = d_start_local + timedelta(days=1)
            d_start_utc = d_start_local.astimezone(timezone.utc)
            d_end_utc = d_end_local.astimezone(timezone.utc)

            day_queued = [dt for dt in queued_times if d_start_utc <= dt < d_end_utc]
            if len(day_queued) < self.settings.max_daily_emails:
                morning_utc = datetime.combine(
                    candidate_date,
                    time(hour=9, minute=0),
                    tzinfo=tz,
                ).astimezone(timezone.utc)
                base = max(day_queued) if day_queued else morning_utc
                return base + timedelta(minutes=jitter)
            candidate_date += timedelta(days=1)

    async def approve_email(self, email_id: int) -> ActionResult:
        """Approve a pending pitch: send immediately if within anti-spam window, else queue."""
        now = datetime.now(timezone.utc)
        async with self.session_factory() as session:
            email = await session.get(OutreachEmail, email_id)
            if email is None:
                return ActionResult(outcome="not_found", detail="Письмо не найдено.")
            if email.status != EmailStatus.PENDING_APPROVAL.value:
                return ActionResult(
                    outcome="already_processed",
                    advertiser_id=email.advertiser_id,
                    detail=f"Текущий статус: {email.status}",
                )

            adv = await session.get(Advertiser, email.advertiser_id)
            if adv is None:
                return ActionResult(outcome="not_found", detail="Рекламодатель не найден.")
            if not adv.contact_email:
                return ActionResult(
                    outcome="missing_email",
                    advertiser_id=adv.id,
                    detail="Отсутствует контактный email.",
                )

            day_start_utc, day_end_utc = self._day_bounds_utc(now)
            sent_today = (
                await session.execute(
                    select(func.count(OutreachEmail.id)).where(
                        OutreachEmail.status == EmailStatus.SENT.value,
                        OutreachEmail.sent_at >= day_start_utc,
                        OutreachEmail.sent_at < day_end_utc,
                    )
                )
            ).scalar_one()

            queued_count = (
                await session.execute(
                    select(func.count(OutreachEmail.id)).where(
                        OutreachEmail.status == EmailStatus.APPROVED_QUEUED.value
                    )
                )
            ).scalar_one()

            last_sent_raw = (
                await session.execute(
                    select(OutreachEmail.sent_at)
                    .where(
                        OutreachEmail.status == EmailStatus.SENT.value,
                        OutreachEmail.sent_at.is_not(None),
                    )
                    .order_by(desc(OutreachEmail.sent_at))
                    .limit(1)
                )
            ).scalar_one_or_none()
            last_sent = _ensure_utc(last_sent_raw) if last_sent_raw else None

            gap_ok = (
                last_sent is None
                or (now - last_sent) >= timedelta(minutes=self.settings.email_min_delay_minutes)
            )
            can_send_now = (
                sent_today < self.settings.max_daily_emails
                and queued_count == 0
                and gap_ok
            )

            if can_send_now:
                in_reply_to = await self._get_in_reply_to_for_step(session, email)
                sent_res = await self.gmail_sender.send_email(
                    to_email=adv.contact_email,
                    subject=email.subject,
                    body_html=email.body_html,
                    thread_id=email.gmail_thread_id,
                    in_reply_to=in_reply_to,
                )
                email.status = EmailStatus.SENT.value
                email.sent_at = now
                email.gmail_message_id = sent_res.gmail_message_id
                email.gmail_thread_id = sent_res.gmail_thread_id
                email.rfc_message_id = sent_res.rfc_message_id
                email.next_followup_at = (
                    now + timedelta(days=self.settings.followup_delay_days)
                    if email.step == 1
                    else None
                )
                adv.status = AdvertiserStatus.IN_PROGRESS.value
                await session.commit()
                return ActionResult(outcome="sent", advertiser_id=adv.id)

            scheduled_at = await self._compute_next_queue_slot(session, now)
            email.status = EmailStatus.APPROVED_QUEUED.value
            email.scheduled_send_at = scheduled_at
            adv.status = AdvertiserStatus.IN_PROGRESS.value
            await session.commit()
            return ActionResult(
                outcome="queued",
                advertiser_id=adv.id,
                scheduled_send_at=scheduled_at,
            )

    async def run_send_queue_dispatch(self) -> int:
        """Dispatch due APPROVED_QUEUED emails respecting daily limits and anti-spam spacing."""
        now = datetime.now(timezone.utc)
        sent_count = 0

        async with self.session_factory() as session:
            day_start_utc, day_end_utc = self._day_bounds_utc(now)
            sent_today = (
                await session.execute(
                    select(func.count(OutreachEmail.id)).where(
                        OutreachEmail.status == EmailStatus.SENT.value,
                        OutreachEmail.sent_at >= day_start_utc,
                        OutreachEmail.sent_at < day_end_utc,
                    )
                )
            ).scalar_one()
            if sent_today >= self.settings.max_daily_emails:
                return 0

            last_sent_raw = (
                await session.execute(
                    select(OutreachEmail.sent_at)
                    .where(
                        OutreachEmail.status == EmailStatus.SENT.value,
                        OutreachEmail.sent_at.is_not(None),
                    )
                    .order_by(desc(OutreachEmail.sent_at))
                    .limit(1)
                )
            ).scalar_one_or_none()
            if last_sent_raw is not None:
                last_sent = _ensure_utc(last_sent_raw)
                if (now - last_sent) < timedelta(minutes=self.settings.email_min_delay_minutes):
                    return 0

            due_res = await session.execute(
                select(OutreachEmail)
                .where(
                    OutreachEmail.status == EmailStatus.APPROVED_QUEUED.value,
                    OutreachEmail.scheduled_send_at <= now,
                )
                .order_by(OutreachEmail.scheduled_send_at.asc(), OutreachEmail.id.asc())
                .limit(1)
            )
            email = due_res.scalar_one_or_none()
            if email is None:
                return 0

            adv = await session.get(Advertiser, email.advertiser_id)
            if (
                adv is None
                or not adv.contact_email
                or adv.status in (AdvertiserStatus.REPLIED.value, AdvertiserStatus.REJECTED.value)
            ):
                email.status = EmailStatus.CANCELLED.value
                await session.commit()
                return 0

            in_reply_to = await self._get_in_reply_to_for_step(session, email)
            sent_res = await self.gmail_sender.send_email(
                to_email=adv.contact_email,
                subject=email.subject,
                body_html=email.body_html,
                thread_id=email.gmail_thread_id,
                in_reply_to=in_reply_to,
            )
            email.status = EmailStatus.SENT.value
            email.sent_at = now
            email.gmail_message_id = sent_res.gmail_message_id
            email.gmail_thread_id = sent_res.gmail_thread_id
            email.rfc_message_id = sent_res.rfc_message_id
            email.next_followup_at = (
                now + timedelta(days=self.settings.followup_delay_days)
                if email.step == 1
                else None
            )
            adv.status = AdvertiserStatus.IN_PROGRESS.value
            await session.commit()
            sent_count = 1

            if self.bot is not None and self.settings.telegram_admin_id > 0:
                try:
                    await notify_email_sent(
                        bot=self.bot,
                        admin_chat_id=self.settings.telegram_admin_id,
                        advertiser=adv,
                        email=email,
                    )
                except Exception as exc:
                    logger.warning("Failed Telegram notification on queued send: %s", exc)

        return sent_count

    async def draft_email(self, email_id: int) -> ActionResult:
        """Save pending outreach email into Gmail Drafts without sending."""
        async with self.session_factory() as session:
            email = await session.get(OutreachEmail, email_id)
            if email is None:
                return ActionResult(outcome="not_found", detail="Письмо не найдено.")
            if email.status != EmailStatus.PENDING_APPROVAL.value:
                return ActionResult(
                    outcome="already_processed",
                    advertiser_id=email.advertiser_id,
                    detail=f"Текущий статус: {email.status}",
                )

            adv = await session.get(Advertiser, email.advertiser_id)
            if adv is None:
                return ActionResult(outcome="not_found", detail="Рекламодатель не найден.")
            if not adv.contact_email:
                return ActionResult(
                    outcome="missing_email",
                    advertiser_id=adv.id,
                    detail="Отсутствует контактный email.",
                )

            in_reply_to = await self._get_in_reply_to_for_step(session, email)
            draft_res = await self.gmail_sender.create_draft(
                to_email=adv.contact_email,
                subject=email.subject,
                body_html=email.body_html,
                thread_id=email.gmail_thread_id,
                in_reply_to=in_reply_to,
            )
            email.status = EmailStatus.DRAFTED.value
            email.gmail_draft_id = draft_res.gmail_draft_id
            if draft_res.gmail_thread_id:
                email.gmail_thread_id = draft_res.gmail_thread_id
            await session.commit()
            return ActionResult(outcome="drafted", advertiser_id=adv.id)

    async def reject_email(self, email_id: int) -> bool:
        """Reject a pending pitch (cancels email and rejects primary advertiser)."""
        async with self.session_factory() as session:
            email = await session.get(OutreachEmail, email_id)
            if email is None or email.status != EmailStatus.PENDING_APPROVAL.value:
                return False

            email.status = EmailStatus.CANCELLED.value
            adv = await session.get(Advertiser, email.advertiser_id)
            if adv is not None and email.step == 1:
                adv.status = AdvertiserStatus.REJECTED.value
                adv.rejection_reason = "Отклонено владельцем канала в Telegram."
            await session.commit()
            return True

    async def regenerate_email(
        self,
        email_id: int,
        feedback: str | None = None,
    ) -> tuple[OutreachEmail, Advertiser]:
        """Re-generate pitch content via Gemini using owner's remarks."""
        async with self.session_factory() as session:
            email = await session.get(OutreachEmail, email_id)
            if email is None:
                raise ValueError(f"Email {email_id} not found")
            if email.status != EmailStatus.PENDING_APPROVAL.value:
                raise ValueError(f"Email {email_id} is no longer pending approval ({email.status})")

            adv = await session.get(Advertiser, email.advertiser_id)
            if adv is None:
                raise ValueError(f"Advertiser {email.advertiser_id} not found")

            snapshot = await self.youtube_stats.ensure_fresh_snapshot(session)
            personal_kit_url = await self._resolve_personal_mediakit_url(session, adv)
            if email.step > 1:
                fu = await self.gemini_agent.generate_followup(
                    advertiser=adv,
                    primary_email=email,
                    snapshot=snapshot,
                    media_kit_url_override=personal_kit_url,
                )
                email.subject = fu.subject[:500]
                email.body_html = fu.body_html
                email.reasoning = fu.reasoning
            else:
                pitch = await self.gemini_agent.generate_pitch(
                    advertiser=adv,
                    snapshot=snapshot,
                    feedback=feedback,
                    previous_pitch=email,
                    media_kit_url_override=personal_kit_url,
                )
                email.subject = pitch.subject[:500]
                email.body_html = pitch.body_html
                email.matched_video_url = pitch.matched_video_url[:512]
                email.reasoning = pitch.reasoning

            await session.commit()
            await session.refresh(email)
            await session.refresh(adv)
            return email, adv

    # ------------------------------------------------------------------
    # Reply Monitoring & Follow-ups
    # ------------------------------------------------------------------

    async def run_reply_check_and_followups(self) -> dict[str, int]:
        """Check Gmail threads for replies and enqueue follow-up pitches after delay."""
        summary = {
            "threads_checked": 0,
            "replies_found": 0,
            "followups_created": 0,
        }
        now = datetime.now(timezone.utc)

        async with self.session_factory() as session:
            # 1. Check active threads for replies
            threads_res = await session.execute(
                select(OutreachEmail, Advertiser)
                .join(Advertiser, OutreachEmail.advertiser_id == Advertiser.id)
                .where(
                    Advertiser.status == AdvertiserStatus.IN_PROGRESS.value,
                    OutreachEmail.status == EmailStatus.SENT.value,
                    OutreachEmail.gmail_thread_id.is_not(None),
                )
                .order_by(OutreachEmail.id.asc())
            )
            seen_threads: set[str] = set()
            for email_row, adv in threads_res.all():
                tid = email_row.gmail_thread_id
                if not tid or tid in seen_threads:
                    continue
                seen_threads.add(tid)
                summary["threads_checked"] += 1

                try:
                    reply_status = await self.gmail_sender.check_thread_reply(tid)
                except Exception as exc:
                    logger.warning("Failed checking Gmail thread %s: %s", tid, exc)
                    continue

                if reply_status.has_reply:
                    summary["replies_found"] += 1
                    adv.status = AdvertiserStatus.REPLIED.value
                    # Cancel pending/queued follow-ups & clear scheduled follow-up markers
                    adv_emails_res = await session.execute(
                        select(OutreachEmail).where(OutreachEmail.advertiser_id == adv.id)
                    )
                    for item in adv_emails_res.scalars().all():
                        if item.status in (
                            EmailStatus.PENDING_APPROVAL.value,
                            EmailStatus.APPROVED_QUEUED.value,
                        ):
                            item.status = EmailStatus.CANCELLED.value
                        item.next_followup_at = None
                    await session.commit()

                    if self.bot is not None and self.settings.telegram_admin_id > 0:
                        try:
                            await notify_reply_received(
                                bot=self.bot,
                                admin_chat_id=self.settings.telegram_admin_id,
                                advertiser=adv,
                                email=email_row,
                                reply=reply_status,
                            )
                        except Exception as exc:
                            logger.warning("Failed sending reply notification: %s", exc)
                elif reply_status.is_bounce:
                    adv.status = AdvertiserStatus.REJECTED.value
                    adv.rejection_reason = "Delivery bounce (неверный email адрес)."
                    adv_emails_res = await session.execute(
                        select(OutreachEmail).where(OutreachEmail.advertiser_id == adv.id)
                    )
                    for item in adv_emails_res.scalars().all():
                        item.next_followup_at = None
                    await session.commit()

                    if self.bot is not None and self.settings.telegram_admin_id > 0:
                        try:
                            await notify_bounce(
                                bot=self.bot,
                                admin_chat_id=self.settings.telegram_admin_id,
                                advertiser=adv,
                                email=email_row,
                            )
                        except Exception as exc:
                            logger.warning("Failed sending bounce notification: %s", exc)

            # 2. Generate follow-ups for unanswered primary emails after FOLLOWUP_DELAY_DAYS
            due_fu_res = await session.execute(
                select(OutreachEmail, Advertiser)
                .join(Advertiser, OutreachEmail.advertiser_id == Advertiser.id)
                .where(
                    OutreachEmail.step == 1,
                    OutreachEmail.status == EmailStatus.SENT.value,
                    OutreachEmail.next_followup_at.is_not(None),
                    OutreachEmail.next_followup_at <= now,
                    Advertiser.status == AdvertiserStatus.IN_PROGRESS.value,
                )
            )
            due_rows = due_fu_res.all()
            if due_rows:
                snapshot = await self.youtube_stats.get_latest_snapshot(session)
            else:
                snapshot = None

            for primary_email, adv in due_rows:
                existing_fu = (
                    await session.execute(
                        select(OutreachEmail.id)
                        .where(
                            OutreachEmail.advertiser_id == adv.id,
                            OutreachEmail.step >= 2,
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if existing_fu is not None:
                    primary_email.next_followup_at = None
                    await session.commit()
                    continue

                personal_kit_url = await self._resolve_personal_mediakit_url(session, adv)
                try:
                    fu_out = await self.gemini_agent.generate_followup(
                        advertiser=adv,
                        primary_email=primary_email,
                        snapshot=snapshot,
                        media_kit_url_override=personal_kit_url,
                    )
                except Exception as exc:
                    logger.warning("Follow-up generation failed for %s: %s", adv.domain, exc)
                    continue

                fu_email = OutreachEmail(
                    advertiser_id=adv.id,
                    step=2,
                    subject=fu_out.subject[:500],
                    body_html=fu_out.body_html,
                    reasoning=fu_out.reasoning,
                    gmail_thread_id=primary_email.gmail_thread_id,
                    status=EmailStatus.PENDING_APPROVAL.value,
                )
                primary_email.next_followup_at = None
                session.add(fu_email)
                await session.commit()
                await session.refresh(fu_email)
                summary["followups_created"] += 1

                if self.bot is not None and self.settings.telegram_admin_id > 0:
                    try:
                        tg_msg_id = await send_pitch_for_approval(
                            bot=self.bot,
                            admin_chat_id=self.settings.telegram_admin_id,
                            email=fu_email,
                            advertiser=adv,
                            mediakit_url=personal_kit_url,
                        )
                        fu_email.telegram_message_id = tg_msg_id
                        await session.commit()
                    except Exception as exc:
                        logger.warning("Failed sending Telegram follow-up card: %s", exc)

        logger.info("Reply check & follow-up summary: %s", summary)
        return summary

    # ------------------------------------------------------------------
    # Management Helpers (Telegram Commands & Live Media Kit)
    # ------------------------------------------------------------------

    async def get_mediakit_url_for_advertiser(self, advertiser_id: int) -> str | None:
        async with self.session_factory() as session:
            adv = await session.get(Advertiser, advertiser_id)
            if adv is None:
                return None
            return await self._resolve_personal_mediakit_url(session, adv)

    async def create_mediakit_link(
        self,
        target: str,
        sections: list[str] | None = None,
        ttl_days: int | None = None,
    ) -> tuple[MediaKitAccessToken, str]:
        """Mint a Live Media Kit access link for an advertiser ID or arbitrary brand label."""
        if self.mediakit_access is None:
            raise RuntimeError("MediaKitAccessService is not configured.")

        async with self.session_factory() as session:
            adv_id: int | None = None
            label = target.strip()
            if target.strip().isdigit():
                adv = await session.get(Advertiser, int(target.strip()))
                if adv is None:
                    raise ValueError(f"Рекламодатель с ID {target} не найден.")
                adv_id = adv.id
                label = adv.brand_name

            tok_row = await self.mediakit_access.create_access_token(
                session=session,
                label=label,
                advertiser_id=adv_id,
                allowed_sections=sections,
                ttl_days=ttl_days,
            )
            url = self.mediakit_access.build_portal_url(tok_row.token)
            return tok_row, url

    async def list_mediakit_links(self) -> list[MediaKitAccessToken]:
        if self.mediakit_access is None:
            return []
        async with self.session_factory() as session:
            return await self.mediakit_access.list_active_tokens(session)

    async def revoke_mediakit_link(self, token_id: int) -> bool:
        if self.mediakit_access is None:
            return False
        async with self.session_factory() as session:
            return await self.mediakit_access.revoke_token(session, token_id)

    async def list_competitors(self) -> list[Competitor]:
        async with self.session_factory() as session:
            await self.lead_scraper.sync_competitors_from_config(session)
            res = await session.execute(select(Competitor).order_by(Competitor.id))
            return list(res.scalars().all())

    async def add_competitor(self, identifier: str) -> Competitor:
        ident = identifier.strip()
        async with self.session_factory() as session:
            res = await session.execute(
                select(Competitor).where(Competitor.identifier == ident)
            )
            comp = res.scalar_one_or_none()
            if comp is None:
                comp = Competitor(identifier=ident, is_active=True)
                session.add(comp)
            else:
                comp.is_active = True
            await session.commit()
            await session.refresh(comp)
            return comp

    async def update_advertiser_email(
        self,
        advertiser_id: int,
        email: str,
    ) -> Advertiser | None:
        async with self.session_factory() as session:
            adv = await session.get(Advertiser, advertiser_id)
            if adv is None:
                return None
            adv.contact_email = email.strip().lower()[:320]
            await session.commit()
            await session.refresh(adv)
            return adv

    async def get_status_summary(self) -> dict[str, int]:
        now = datetime.now(timezone.utc)
        day_start_utc, day_end_utc = self._day_bounds_utc(now)

        async with self.session_factory() as session:
            adv_counts_res = await session.execute(
                select(Advertiser.status, func.count(Advertiser.id)).group_by(Advertiser.status)
            )
            adv_counts = dict(adv_counts_res.all())

            web_adv_count = (
                await session.execute(
                    select(func.count(Advertiser.id)).where(
                        Advertiser.discovery_source == DiscoverySource.WEB_RESEARCH.value
                    )
                )
            ).scalar_one()

            email_counts_res = await session.execute(
                select(OutreachEmail.status, func.count(OutreachEmail.id)).group_by(
                    OutreachEmail.status
                )
            )
            email_counts = dict(email_counts_res.all())

            sent_today = (
                await session.execute(
                    select(func.count(OutreachEmail.id)).where(
                        OutreachEmail.status == EmailStatus.SENT.value,
                        OutreachEmail.sent_at >= day_start_utc,
                        OutreachEmail.sent_at < day_end_utc,
                    )
                )
            ).scalar_one()

            active_links = (
                await session.execute(
                    select(func.count(MediaKitAccessToken.id)).where(
                        MediaKitAccessToken.is_revoked.is_(False),
                        MediaKitAccessToken.expires_at > now,
                    )
                )
            ).scalar_one()

            total_views = (
                await session.execute(
                    select(func.coalesce(func.sum(MediaKitAccessToken.view_count), 0))
                )
            ).scalar_one()

        return {
            "total_advertisers": sum(adv_counts.values()),
            "web_research_advertisers": web_adv_count,
            "new_advertisers": adv_counts.get(AdvertiserStatus.NEW.value, 0),
            "qualified_advertisers": adv_counts.get(AdvertiserStatus.QUALIFIED.value, 0),
            "in_progress_advertisers": adv_counts.get(AdvertiserStatus.IN_PROGRESS.value, 0),
            "replied_advertisers": adv_counts.get(AdvertiserStatus.REPLIED.value, 0),
            "rejected_advertisers": adv_counts.get(AdvertiserStatus.REJECTED.value, 0),
            "pending_approval": email_counts.get(EmailStatus.PENDING_APPROVAL.value, 0),
            "queued_emails": email_counts.get(EmailStatus.APPROVED_QUEUED.value, 0),
            "sent_total": email_counts.get(EmailStatus.SENT.value, 0),
            "drafted_total": email_counts.get(EmailStatus.DRAFTED.value, 0),
            "sent_today": sent_today,
            "max_daily_emails": self.settings.max_daily_emails,
            "active_mediakit_links": active_links,
            "total_mediakit_views": int(total_views or 0),
        }
