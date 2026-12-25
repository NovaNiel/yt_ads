"""SQLAlchemy 2.0 ORM models and domain status enums."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    """Return current UTC timezone-aware datetime."""
    return datetime.now(timezone.utc)


JSONB_TYPE = JSON().with_variant(JSONB(), "postgresql")


class AdvertiserStatus(StrEnum):
    """Lifecycle status of a discovered advertiser lead."""

    NEW = "new"
    QUALIFIED = "qualified"
    REJECTED = "rejected"
    IN_PROGRESS = "in_progress"
    REPLIED = "replied"


class DiscoverySource(StrEnum):
    """Origin where an advertiser lead was discovered."""

    YOUTUBE_COMPETITOR = "youtube_competitor"
    WEB_RESEARCH = "web_research"


class EmailStatus(StrEnum):
    """Lifecycle status of an outreach email."""

    PENDING_APPROVAL = "pending_approval"
    APPROVED_QUEUED = "approved_queued"
    SENT = "sent"
    DRAFTED = "drafted"
    CANCELLED = "cancelled"


class Base(DeclarativeBase):
    """Declarative base class for all ORM models."""


class ChannelSnapshot(Base):
    """Periodic snapshot of owner's YouTube channel analytics and recent videos."""

    __tablename__ = "channel_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        nullable=False,
        index=True,
    )
    subscribers: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    avg_views_10: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    demographics_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB_TYPE,
        nullable=False,
        default=dict,
    )
    top_videos_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB_TYPE,
        nullable=False,
        default=list,
    )


class Competitor(Base):
    """Competitor YouTube channel monitored for brand integrations."""

    __tablename__ = "competitors"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    identifier: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    resolved_channel_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    uploads_playlist_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_scraped_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        nullable=False,
    )

    scraped_videos: Mapped[list[ScrapedVideo]] = relationship(
        back_populates="competitor",
        cascade="save-update, merge",
    )


class ScrapedVideo(Base):
    """Record of a competitor video already inspected to prevent duplicate Gemini calls."""

    __tablename__ = "scraped_videos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    video_id: Mapped[str] = mapped_column(
        String(32),
        unique=True,
        nullable=False,
        index=True,
    )
    competitor_id: Mapped[int | None] = mapped_column(
        ForeignKey("competitors.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    url: Mapped[str] = mapped_column(String(512), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    has_sponsor_signals: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
    )
    scraped_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        nullable=False,
    )

    competitor: Mapped[Competitor | None] = relationship(back_populates="scraped_videos")


class Advertiser(Base):
    """Discovered advertiser company deduplicated by domain."""

    __tablename__ = "advertisers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    brand_name: Mapped[str] = mapped_column(String(255), nullable=False)
    domain: Mapped[str] = mapped_column(
        String(255),
        unique=True,
        nullable=False,
        index=True,
    )
    website_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    contact_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    source_video_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    integration_context: Mapped[str | None] = mapped_column(Text, nullable=True)
    relevance_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    discovery_source: Mapped[str] = mapped_column(
        String(64),
        default=DiscoverySource.YOUTUBE_COMPETITOR.value,
        server_default=DiscoverySource.YOUTUBE_COMPETITOR.value,
        nullable=False,
        index=True,
    )
    research_evidence: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(32),
        default=AdvertiserStatus.NEW.value,
        nullable=False,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        onupdate=utcnow,
        nullable=False,
    )

    outreach_emails: Mapped[list[OutreachEmail]] = relationship(
        back_populates="advertiser",
        cascade="all, delete-orphan",
    )
    mediakit_tokens: Mapped[list[MediaKitAccessToken]] = relationship(
        back_populates="advertiser",
        cascade="all, delete-orphan",
    )


class OutreachEmail(Base):
    """Outreach email (primary pitch or follow-up) tracked through HITL and Gmail."""

    __tablename__ = "outreach_emails"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    advertiser_id: Mapped[int] = mapped_column(
        ForeignKey("advertisers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    step: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    subject: Mapped[str] = mapped_column(String(500), nullable=False)
    body_html: Mapped[str] = mapped_column(Text, nullable=False)
    matched_video_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    reasoning: Mapped[str | None] = mapped_column(Text, nullable=True)
    gmail_thread_id: Mapped[str | None] = mapped_column(
        String(128),
        nullable=True,
        index=True,
    )
    gmail_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    rfc_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    gmail_draft_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    status: Mapped[str] = mapped_column(
        String(32),
        default=EmailStatus.PENDING_APPROVAL.value,
        nullable=False,
        index=True,
    )
    scheduled_send_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    next_followup_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        onupdate=utcnow,
        nullable=False,
    )

    advertiser: Mapped[Advertiser] = relationship(back_populates="outreach_emails")


class MediaKitAccessToken(Base):
    """Scoped, expiring access token for an advertiser's Live Media Kit portal."""

    __tablename__ = "mediakit_access_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    token: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        nullable=False,
        index=True,
    )
    advertiser_id: Mapped[int | None] = mapped_column(
        ForeignKey("advertisers.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    label: Mapped[str] = mapped_column(String(255), nullable=False)
    allowed_sections: Mapped[list[str]] = mapped_column(
        JSONB_TYPE,
        nullable=False,
        default=list,
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    is_revoked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    view_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    first_viewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_viewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_notified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    ai_questions_used: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        nullable=False,
    )

    advertiser: Mapped[Advertiser | None] = relationship(back_populates="mediakit_tokens")
    view_events: Mapped[list[MediaKitViewEvent]] = relationship(
        back_populates="access_token",
        cascade="all, delete-orphan",
    )


class MediaKitViewEvent(Base):
    """Audit event recorded when an advertiser accesses or queries the Live Media Kit."""

    __tablename__ = "mediakit_view_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    token_id: Mapped[int] = mapped_column(
        ForeignKey("mediakit_access_tokens.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    ip_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(255), nullable=True)
    viewed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        nullable=False,
        index=True,
    )

    access_token: Mapped[MediaKitAccessToken] = relationship(back_populates="view_events")

