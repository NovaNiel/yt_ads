"""Scoped Live Media Kit Access Service: token lifecycle, field projection & view audit."""

from __future__ import annotations

import hashlib
import logging
import secrets
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import (
    Advertiser,
    ChannelSnapshot,
    MediaKitAccessToken,
    MediaKitViewEvent,
)
from app.schemas import (
    CountryShare,
    MediaKitQuestionResponse,
    PublicCaseStudyVideo,
    PublicMediaKitData,
    PublicOverviewStats,
    PublicPeriodBreakdown,
)
from app.services.gemini_agent import GeminiAgentService

logger = logging.getLogger(__name__)

ALLOWED_SECTIONS: tuple[str, ...] = (
    "overview",
    "geography",
    "demographics",
    "case_studies",
    "pricing",
    "calculator",
    "ai_assistant",
)
_ALLOWED_SET: set[str] = set(ALLOWED_SECTIONS)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_sections(
    raw_sections: Iterable[str] | None,
    default_sections: list[str] | None = None,
) -> list[str]:
    """Filter requested sections strictly against ALLOWED_SECTIONS."""
    source = list(raw_sections) if raw_sections is not None else list(default_sections or ["overview"])
    cleaned: list[str] = []
    for item in source:
        norm = str(item).strip().lower()
        if norm in _ALLOWED_SET and norm not in cleaned:
            cleaned.append(norm)
    return cleaned or ["overview"]


def _hash_ip(ip_address: str | None) -> str | None:
    if not ip_address:
        return None
    return hashlib.sha256(ip_address.strip().encode("utf-8")).hexdigest()[:32]


class MediaKitAccessService:
    """Manages expiring, scoped access tokens and sanitized projections of ChannelSnapshot."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def build_portal_url(self, token: str) -> str:
        """Build public URL for a Live Media Kit token, or empty string if portal URL unset."""
        base = self.settings.portal_public_base_url.strip().rstrip("/")
        if not base:
            return ""
        return f"{base}/kit/{token}"

    async def create_access_token(
        self,
        session: AsyncSession,
        label: str,
        advertiser_id: int | None = None,
        allowed_sections: Iterable[str] | None = None,
        ttl_days: int | None = None,
    ) -> MediaKitAccessToken:
        """Mint a new scoped MediaKitAccessToken."""
        sections = normalize_sections(
            allowed_sections,
            default_sections=self.settings.portal_default_scopes_list,
        )
        effective_ttl = ttl_days if ttl_days is not None else self.settings.portal_token_ttl_days
        now = datetime.now(timezone.utc)
        row = MediaKitAccessToken(
            token=secrets.token_urlsafe(32),
            advertiser_id=advertiser_id,
            label=label.strip()[:255] or "Guest Advertiser",
            allowed_sections=sections,
            expires_at=now + timedelta(days=max(1, effective_ttl)),
            is_revoked=False,
        )
        session.add(row)
        await session.commit()
        await session.refresh(row)
        return row

    async def get_or_create_advertiser_token(
        self,
        session: AsyncSession,
        advertiser: Advertiser,
        allowed_sections: Iterable[str] | None = None,
    ) -> MediaKitAccessToken:
        """Return an active non-expired token for the advertiser or create a fresh one."""
        now = datetime.now(timezone.utc)
        res = await session.execute(
            select(MediaKitAccessToken)
            .where(
                MediaKitAccessToken.advertiser_id == advertiser.id,
                MediaKitAccessToken.is_revoked.is_(False),
                MediaKitAccessToken.expires_at > now,
            )
            .order_by(desc(MediaKitAccessToken.id))
            .limit(1)
        )
        existing = res.scalar_one_or_none()
        if existing is not None:
            return existing

        return await self.create_access_token(
            session=session,
            label=advertiser.brand_name,
            advertiser_id=advertiser.id,
            allowed_sections=allowed_sections,
        )

    async def validate_token(
        self,
        session: AsyncSession,
        token_str: str,
    ) -> tuple[MediaKitAccessToken | None, str]:
        """Validate token existence, revocation, and expiration."""
        clean_tok = token_str.strip()
        if not clean_tok:
            return None, "not_found"
        res = await session.execute(
            select(MediaKitAccessToken).where(MediaKitAccessToken.token == clean_tok)
        )
        row = res.scalar_one_or_none()
        if row is None:
            return None, "not_found"
        if row.is_revoked:
            return None, "revoked"
        if _ensure_utc(row.expires_at) <= datetime.now(timezone.utc):
            return None, "expired"
        return row, "ok"

    async def revoke_token(self, session: AsyncSession, token_id: int) -> bool:
        """Revoke an existing token by ID."""
        row = await session.get(MediaKitAccessToken, token_id)
        if row is None:
            return False
        row.is_revoked = True
        await session.commit()
        return True

    async def list_active_tokens(
        self,
        session: AsyncSession,
        limit: int = 20,
    ) -> list[MediaKitAccessToken]:
        """Return recent active (non-revoked, non-expired) Live Media Kit tokens."""
        now = datetime.now(timezone.utc)
        res = await session.execute(
            select(MediaKitAccessToken)
            .where(
                MediaKitAccessToken.is_revoked.is_(False),
                MediaKitAccessToken.expires_at > now,
            )
            .order_by(desc(MediaKitAccessToken.id))
            .limit(limit)
        )
        return list(res.scalars().all())

    def build_public_media_kit(
        self,
        token: MediaKitAccessToken,
        snapshot: ChannelSnapshot | None,
    ) -> PublicMediaKitData:
        """Project ChannelSnapshot strictly through the token's allowed_sections allowlist."""
        allowed = normalize_sections(token.allowed_sections, ["overview"])
        allowed_set = set(allowed)

        demo = snapshot.demographics_json if (snapshot and isinstance(snapshot.demographics_json, dict)) else {}
        p28_raw: dict[str, Any] = demo.get("period_28d", {}) if isinstance(demo.get("period_28d"), dict) else {}
        p90_raw: dict[str, Any] = demo.get("period_90d", {}) if isinstance(demo.get("period_90d"), dict) else {}

        overview: PublicOverviewStats | None = None
        if "overview" in allowed_set and snapshot is not None:
            overview = PublicOverviewStats(
                subscribers=int(snapshot.subscribers or 0),
                avg_views_10=int(snapshot.avg_views_10 or 0),
                views_28d=int(p28_raw.get("views", 0) or 0),
                views_90d=int(p90_raw.get("views", 0) or 0),
                avg_view_percentage_28d=float(p28_raw.get("average_view_percentage", 0.0) or 0.0),
                avg_view_percentage_90d=float(p90_raw.get("average_view_percentage", 0.0) or 0.0),
            )

        def _build_period(raw: dict[str, Any]) -> PublicPeriodBreakdown | None:
            if "geography" not in allowed_set and "demographics" not in allowed_set:
                return None
            top_countries: list[CountryShare] | None = None
            gender: dict[str, float] | None = None
            age_group: dict[str, float] | None = None
            if "geography" in allowed_set:
                top_countries = [
                    CountryShare.model_validate(item)
                    for item in raw.get("top_countries", [])[:5]
                    if isinstance(item, dict)
                ]
            if "demographics" in allowed_set:
                raw_gender = raw.get("gender")
                raw_age = raw.get("age_group")
                gender = {str(k): float(v) for k, v in raw_gender.items()} if isinstance(raw_gender, dict) else {}
                age_group = {str(k): float(v) for k, v in raw_age.items()} if isinstance(raw_age, dict) else {}
            return PublicPeriodBreakdown(
                top_countries=top_countries,
                gender=gender,
                age_group=age_group,
            )

        case_studies: list[PublicCaseStudyVideo] | None = None
        if "case_studies" in allowed_set:
            videos = snapshot.top_videos_json if (snapshot and isinstance(snapshot.top_videos_json, list)) else []
            case_studies = [
                PublicCaseStudyVideo(
                    title=str(v.get("title", "")),
                    url=str(v.get("url", "")),
                    views=int(v.get("views", 0) or 0),
                    published_at=v.get("published_at"),
                )
                for v in videos[:10]
                if isinstance(v, dict) and v.get("url")
            ]

        pricing = self.settings.ad_formats_pricing if "pricing" in allowed_set else None
        calculator_enabled = "calculator" in allowed_set and "overview" in allowed_set
        ai_enabled = "ai_assistant" in allowed_set
        remaining_q = (
            max(0, self.settings.portal_max_ai_questions - int(token.ai_questions_used or 0))
            if ai_enabled
            else 0
        )

        return PublicMediaKitData(
            channel_name=self.settings.channel_name,
            channel_niche=self.settings.channel_niche,
            channel_language=self.settings.channel_language,
            recipient_label=token.label,
            updated_at=snapshot.created_at if snapshot is not None else None,
            expires_at=_ensure_utc(token.expires_at),
            allowed_sections=allowed,
            overview=overview,
            period_28d=_build_period(p28_raw),
            period_90d=_build_period(p90_raw),
            case_studies=case_studies,
            pricing=pricing,
            calculator_enabled=calculator_enabled,
            ai_assistant_enabled=ai_enabled,
            ai_questions_remaining=remaining_q,
        )

    async def record_view_and_should_notify(
        self,
        session: AsyncSession,
        token: MediaKitAccessToken,
        event_type: str,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> bool:
        """Audit portal access and return True if Telegram view notification should fire."""
        now = datetime.now(timezone.utc)
        event = MediaKitViewEvent(
            token_id=token.id,
            event_type=event_type[:32],
            ip_hash=_hash_ip(ip_address),
            user_agent=(user_agent or "")[:255] or None,
            viewed_at=now,
        )
        session.add(event)

        should_notify = False
        if event_type == "page_view":
            token.view_count = int(token.view_count or 0) + 1
            if token.first_viewed_at is None:
                token.first_viewed_at = now
            token.last_viewed_at = now

            cooldown = timedelta(hours=self.settings.portal_notify_cooldown_hours)
            if token.last_notified_at is None or (now - _ensure_utc(token.last_notified_at)) >= cooldown:
                token.last_notified_at = now
                should_notify = True

        await session.commit()
        return should_notify

    async def ask_scoped_assistant(
        self,
        session: AsyncSession,
        token: MediaKitAccessToken,
        snapshot: ChannelSnapshot | None,
        question: str,
        gemini_agent: GeminiAgentService,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> MediaKitQuestionResponse:
        """Answer advertiser Q&A strictly from allowed Media Kit fields with per-token quota."""
        allowed = set(normalize_sections(token.allowed_sections, ["overview"]))
        if "ai_assistant" not in allowed:
            raise PermissionError("AI-ассистент не включён в этот токен доступа.")

        if int(token.ai_questions_used or 0) >= self.settings.portal_max_ai_questions:
            raise RuntimeError("quota_exceeded")

        public_kit = self.build_public_media_kit(token, snapshot)
        answer = await gemini_agent.answer_mediakit_question(public_kit, question)

        token.ai_questions_used = int(token.ai_questions_used or 0) + 1
        session.add(
            MediaKitViewEvent(
                token_id=token.id,
                event_type="ai_question",
                ip_hash=_hash_ip(ip_address),
                user_agent=(user_agent or "")[:255] or None,
                viewed_at=datetime.now(timezone.utc),
            )
        )
        await session.commit()

        remaining = max(0, self.settings.portal_max_ai_questions - token.ai_questions_used)
        return MediaKitQuestionResponse(answer=answer, remaining_questions=remaining)
