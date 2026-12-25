"""Pydantic v2 schemas for Gemini Structured Outputs and internal service DTOs."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Gemini Structured Outputs schemas
# ---------------------------------------------------------------------------


class ExtractedSponsor(BaseModel):
    """Single sponsor integration extracted from a competitor video description."""

    brand_name: str = Field(description="Название бренда или рекламируемого продукта.")
    website_url: str | None = Field(
        default=None,
        description="URL сайта бренда без UTM-меток и трекинговых параметров, если присутствует.",
    )
    contact_email: str | None = Field(
        default=None,
        description="Контактный email бренда, если он явно указан в описании.",
    )
    integration_context: str = Field(
        description="Краткое описание продукта, оффера и контекста рекламной интеграции."
    )
    promo_code: str | None = Field(
        default=None,
        description="Указанный промокод (если есть).",
    )
    erid_token: str | None = Field(
        default=None,
        description="Токен рекламной маркировки erid (если есть).",
    )


class ExtractedSponsors(BaseModel):
    """List of sponsors extracted from a single YouTube video description."""

    sponsors: list[ExtractedSponsor] = Field(
        default_factory=list,
        description="Список найденных платных спонсоров/рекламодателей.",
    )


class LeadQualification(BaseModel):
    """Result of qualifying an advertiser against the channel profile and audience."""

    is_relevant: bool = Field(
        description="Подходит ли рекламодатель каналу по тематике, гео и аудитории."
    )
    relevance_score: int = Field(
        ge=1,
        le=10,
        description="Оценка релевантности от 1 до 10.",
    )
    rejection_reason: str | None = Field(
        default=None,
        description="Причина отклонения, если оценка ниже 7 или бренд нерелевантен.",
    )


class PitchOutput(BaseModel):
    """Generated personalized commercial pitch for an advertiser."""

    subject: str = Field(description="Цепляющая тема письма без спам-триггеров.")
    body_html: str = Field(
        description="Персонализированный HTML-текст письма (до 150-200 слов)."
    )
    matched_video_url: str = Field(
        description="Точный URL наиболее релевантного ролика с канала из предоставленного списка."
    )
    reasoning: str = Field(
        description="Краткое пояснение для владельца канала в Telegram, почему выбран этот оффер."
    )


class FollowUpOutput(BaseModel):
    """Generated short follow-up email for an unanswered primary pitch."""

    subject: str = Field(description="Тема письма (как правило Re: <тема первого письма>).")
    body_html: str = Field(description="Короткий вежливый HTML-текст follow-up (50-80 слов).")
    reasoning: str = Field(
        description="Краткое пояснение подхода для follow-up в Telegram."
    )


# ---------------------------------------------------------------------------
# Internal Service DTOs
# ---------------------------------------------------------------------------


class VideoInfo(BaseModel):
    """Metadata and metrics of a channel video."""

    video_id: str
    title: str
    url: str
    views: int = 0
    tags: list[str] = Field(default_factory=list)
    duration_seconds: int = 0
    published_at: str | None = None


class CountryShare(BaseModel):
    """Top country viewer statistics."""

    country: str
    views: int
    share_percent: float


class PeriodAnalytics(BaseModel):
    """YouTube Analytics metrics for a specific time window."""

    days: int
    start_date: str
    end_date: str
    views: int = 0
    average_view_percentage: float = 0.0
    top_countries: list[CountryShare] = Field(default_factory=list)
    gender: dict[str, float] = Field(default_factory=dict)
    age_group: dict[str, float] = Field(default_factory=dict)


class ChannelAnalyticsData(BaseModel):
    """Aggregated channel analytics snapshot payload."""

    channel_id: str
    channel_title: str = ""
    subscribers: int = 0
    avg_views_10: int = 0
    demographics_json: dict[str, Any] = Field(default_factory=dict)
    top_videos_json: list[dict[str, Any]] = Field(default_factory=list)


class SentEmailResult(BaseModel):
    """Metadata returned by Gmail API after sending a message."""

    gmail_message_id: str
    gmail_thread_id: str
    rfc_message_id: str | None = None


class DraftEmailResult(BaseModel):
    """Metadata returned by Gmail API after creating a draft."""

    gmail_draft_id: str
    gmail_message_id: str | None = None
    gmail_thread_id: str | None = None


class ThreadReplyStatus(BaseModel):
    """Status of a Gmail conversation thread when checking for advertiser replies."""

    thread_id: str
    has_reply: bool = False
    is_bounce: bool = False
    reply_from: str | None = None
    reply_snippet: str | None = None
    reply_date: datetime | None = None
    message_count: int = 0


# ---------------------------------------------------------------------------
# Open-Web Brand Discovery schemas
# ---------------------------------------------------------------------------


class WebDiscoveredBrand(BaseModel):
    """Single prospective advertiser discovered via open-web AI research."""

    brand_name: str = Field(description="Название компании или продукта.")
    website_url: str | None = Field(
        default=None,
        description="Официальный URL бренда (не новостная статья или агрегатор).",
    )
    contact_email: str | None = Field(
        default=None,
        description="Публичный PR/маркетинг email, только если явно найден.",
    )
    product_summary: str = Field(
        description="Краткое описание продукта и почему он подходит аудитории канала."
    )
    sponsorship_signal: str = Field(
        description="Сигнал готовности к рекламе (запуск продукта, найм influencer-менеджера, активность в digital и т.п.)."
    )
    source_url: str | None = Field(
        default=None,
        description="URL источника из поисковой выдачи, подтверждающий актуальность бренда.",
    )


class WebDiscoveredBrands(BaseModel):
    """Structured list of brands parsed from grounded open-web research."""

    brands: list[WebDiscoveredBrand] = Field(
        default_factory=list,
        description="Список отобранных релевантных брендов.",
    )


# ---------------------------------------------------------------------------
# Scoped Live Media Kit public read-only projection schemas
# ---------------------------------------------------------------------------


class PublicOverviewStats(BaseModel):
    """Sanitized overview channel metrics safe to share with prospective sponsors."""

    subscribers: int = 0
    avg_views_10: int = 0
    views_28d: int = 0
    views_90d: int = 0
    avg_view_percentage_28d: float = 0.0
    avg_view_percentage_90d: float = 0.0


class PublicPeriodBreakdown(BaseModel):
    """Scoped audience breakdown for a single reporting window (28d or 90d)."""

    top_countries: list[CountryShare] | None = None
    gender: dict[str, float] | None = None
    age_group: dict[str, float] | None = None


class PublicCaseStudyVideo(BaseModel):
    """Public metadata for a representative long-form channel video."""

    title: str
    url: str
    views: int = 0
    published_at: str | None = None


class PublicMediaKitData(BaseModel):
    """Strictly scoped Live Media Kit payload exposed to a specific token holder."""

    channel_name: str
    channel_niche: str
    channel_language: str
    recipient_label: str
    updated_at: datetime | None = None
    expires_at: datetime
    allowed_sections: list[str] = Field(default_factory=list)
    overview: PublicOverviewStats | None = None
    period_28d: PublicPeriodBreakdown | None = None
    period_90d: PublicPeriodBreakdown | None = None
    case_studies: list[PublicCaseStudyVideo] | None = None
    pricing: str | None = None
    calculator_enabled: bool = False
    ai_assistant_enabled: bool = False
    ai_questions_remaining: int = 0


class MediaKitQuestionRequest(BaseModel):
    """Incoming advertiser question to the scoped Live Media Kit AI assistant."""

    question: str = Field(min_length=2, max_length=600)


class MediaKitQuestionResponse(BaseModel):
    """Answer returned by the scoped Live Media Kit AI assistant."""

    answer: str
    remaining_questions: int

