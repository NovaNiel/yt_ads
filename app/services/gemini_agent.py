"""Module 3: Gemini AI Agent for sponsor extraction, lead qualification, and pitch writing."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, TypeVar

from google import genai
from google.genai import types
from pydantic import BaseModel
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from app.config import Settings
from app.models import Advertiser, ChannelSnapshot, OutreachEmail
from app.schemas import (
    ExtractedSponsors,
    FollowUpOutput,
    LeadQualification,
    PitchOutput,
    PublicMediaKitData,
    WebDiscoveredBrands,
)

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


def _is_retryable_exception(exc: BaseException) -> bool:
    """Avoid retrying deterministic configuration errors such as missing API keys."""
    return not isinstance(exc, ValueError)


class GeminiAgentService:
    """Wraps google-genai SDK with Pydantic Structured Outputs for ad sales tasks."""

    def __init__(
        self,
        settings: Settings,
        client: genai.Client | None = None,
    ) -> None:
        self.settings = settings
        self._client = client

    def _get_client(self) -> genai.Client:
        if self._client is None:
            if not self.settings.gemini_api_key:
                raise ValueError(
                    "GEMINI_API_KEY is not configured. Set it in your .env file."
                )
            self._client = genai.Client(api_key=self.settings.gemini_api_key)
        return self._client

    def _load_prompt(self, filename: str) -> str:
        path: Path = self.settings.prompts_dir / filename
        if not path.exists():
            raise FileNotFoundError(f"Prompt file not found: {path}")
        return path.read_text(encoding="utf-8").strip()

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=8),
        retry=retry_if_exception(_is_retryable_exception),
        reraise=True,
    )
    async def _generate_structured(
        self,
        model: str,
        system_prompt: str,
        user_content: str,
        response_schema: type[T],
        temperature: float = 0.2,
    ) -> T:
        client = self._get_client()
        response = await client.aio.models.generate_content(
            model=model,
            contents=user_content,
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                response_mime_type="application/json",
                response_schema=response_schema,
                temperature=temperature,
            ),
        )

        parsed = getattr(response, "parsed", None)
        if isinstance(parsed, response_schema):
            return parsed
        if isinstance(parsed, dict):
            return response_schema.model_validate(parsed)

        raw_text = getattr(response, "text", None)
        if not raw_text:
            raise RuntimeError("Gemini returned an empty response for structured output.")
        return response_schema.model_validate_json(raw_text)

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=8),
        retry=retry_if_exception(_is_retryable_exception),
        reraise=True,
    )
    async def run_grounded_web_research(
        self,
        user_prompt: str,
        system_prompt: str | None = None,
        model: str | None = None,
    ) -> tuple[str, list[dict[str, str]]]:
        """Execute open-web research using Gemini Google Search grounding (no response_schema)."""
        client = self._get_client()
        sys_instruction = system_prompt or self._load_prompt("web_brand_research.txt")
        target_model = model or self.settings.gemini_research_model

        response = await client.aio.models.generate_content(
            model=target_model,
            contents=user_prompt,
            config=types.GenerateContentConfig(
                system_instruction=sys_instruction,
                tools=[types.Tool(google_search=types.GoogleSearch())],
                temperature=0.3,
            ),
        )

        text = (getattr(response, "text", None) or "").strip()
        sources: list[dict[str, str]] = []
        candidates = getattr(response, "candidates", None) or []
        if candidates:
            grounding_meta = getattr(candidates[0], "grounding_metadata", None)
            chunks = getattr(grounding_meta, "grounding_chunks", None) or []
            seen_uris: set[str] = set()
            for chunk in chunks:
                web = getattr(chunk, "web", None)
                if web is None:
                    continue
                uri = str(getattr(web, "uri", None) or "").strip()
                title = str(getattr(web, "title", None) or "").strip()
                if uri and uri not in seen_uris:
                    seen_uris.add(uri)
                    sources.append({"uri": uri, "title": title})

        return text, sources

    async def parse_web_research_brands(
        self,
        research_text: str,
        grounding_sources: list[dict[str, str]],
    ) -> WebDiscoveredBrands:
        """Convert grounded open-web research output into strict WebDiscoveredBrands JSON."""
        if not research_text.strip():
            return WebDiscoveredBrands(brands=[])

        system_prompt = self._load_prompt("parse_web_research.txt")
        payload = json.dumps(
            {
                "research_text": research_text[:16000],
                "grounding_sources": grounding_sources[:40],
            },
            ensure_ascii=False,
        )
        return await self._generate_structured(
            model=self.settings.gemini_extraction_model,
            system_prompt=system_prompt,
            user_content=payload,
            response_schema=WebDiscoveredBrands,
            temperature=0.1,
        )

    @retry(
        stop=stop_after_attempt(2),
        wait=wait_exponential(multiplier=1, min=1, max=4),
        retry=retry_if_exception(_is_retryable_exception),
        reraise=True,
    )
    async def answer_mediakit_question(
        self,
        public_kit: PublicMediaKitData,
        question: str,
    ) -> str:
        """Answer an advertiser's question strictly using allowed Live Media Kit sections."""
        client = self._get_client()
        system_prompt = self._load_prompt("mediakit_assistant.txt")
        payload = json.dumps(
            {
                "allowed_channel_media_kit": public_kit.model_dump(
                    mode="json",
                    exclude_none=True,
                ),
                "advertiser_question": question.strip(),
            },
            ensure_ascii=False,
        )
        response = await client.aio.models.generate_content(
            model=self.settings.gemini_pitch_model,
            contents=payload,
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=0.3,
            ),
        )
        answer = (getattr(response, "text", None) or "").strip()
        if not answer:
            raise RuntimeError("Gemini returned an empty answer for Media Kit assistant.")
        return answer

    async def extract_sponsors(
        self,
        video_title: str,
        description: str,
    ) -> ExtractedSponsors:
        """Extract paid sponsor mentions, URLs, promo codes, and erid tokens from description."""
        if not description.strip():
            return ExtractedSponsors(sponsors=[])

        system_prompt = self._load_prompt("extract_leads.txt")
        user_payload = json.dumps(
            {
                "video_title": video_title,
                "video_description": description[:8000],
            },
            ensure_ascii=False,
        )
        return await self._generate_structured(
            model=self.settings.gemini_extraction_model,
            system_prompt=system_prompt,
            user_content=user_payload,
            response_schema=ExtractedSponsors,
            temperature=0.1,
        )

    async def qualify_lead(
        self,
        advertiser: Advertiser,
        snapshot: ChannelSnapshot,
    ) -> LeadQualification:
        """Score an advertiser lead (1-10) against channel niche and audience demographics."""
        system_prompt = self._load_prompt("qualify_lead.txt")
        user_payload = json.dumps(
            {
                "channel_profile": {
                    "name": self.settings.channel_name,
                    "niche": self.settings.channel_niche,
                    "language": self.settings.channel_language,
                    "subscribers": snapshot.subscribers,
                    "avg_views_10": snapshot.avg_views_10,
                    "demographics": snapshot.demographics_json,
                },
                "advertiser": {
                    "brand_name": advertiser.brand_name,
                    "domain": advertiser.domain,
                    "website_url": advertiser.website_url,
                    "integration_context": advertiser.integration_context,
                    "discovery_source": advertiser.discovery_source,
                    "research_evidence": advertiser.research_evidence,
                    "source_video_url": advertiser.source_video_url,
                },
                "min_passing_score": self.settings.min_relevance_score,
            },
            ensure_ascii=False,
        )
        return await self._generate_structured(
            model=self.settings.gemini_extraction_model,
            system_prompt=system_prompt,
            user_content=user_payload,
            response_schema=LeadQualification,
            temperature=0.1,
        )

    async def generate_pitch(
        self,
        advertiser: Advertiser,
        snapshot: ChannelSnapshot,
        feedback: str | None = None,
        previous_pitch: OutreachEmail | None = None,
        media_kit_url_override: str | None = None,
    ) -> PitchOutput:
        """Generate a personalized B2B commercial pitch email for an advertiser."""
        system_prompt = self._load_prompt("pitch_writer.txt")
        videos = list(snapshot.top_videos_json or [])
        valid_urls = [v["url"] for v in videos if isinstance(v, dict) and v.get("url")]
        effective_media_kit_url = media_kit_url_override or self.settings.media_kit_url

        payload: dict[str, Any] = {
            "channel": {
                "name": self.settings.channel_name,
                "niche": self.settings.channel_niche,
                "language": self.settings.channel_language,
                "subscribers": snapshot.subscribers,
                "avg_views_10": snapshot.avg_views_10,
                "demographics": snapshot.demographics_json,
                "recent_videos": videos[:15],
                "ad_formats_pricing": self.settings.ad_formats_pricing,
                "media_kit_url": effective_media_kit_url,
                "sender_name": self.settings.sender_name,
                "sender_role": self.settings.sender_role,
            },
            "advertiser": {
                "brand_name": advertiser.brand_name,
                "domain": advertiser.domain,
                "website_url": advertiser.website_url,
                "contact_email": advertiser.contact_email,
                "integration_context": advertiser.integration_context,
                "discovery_source": advertiser.discovery_source,
                "research_evidence": advertiser.research_evidence,
                "relevance_score": advertiser.relevance_score,
            },
        }
        if previous_pitch is not None:
            payload["previous_pitch"] = {
                "subject": previous_pitch.subject,
                "body_html": previous_pitch.body_html,
            }
        if feedback:
            payload["owner_feedback_for_regeneration"] = feedback

        result = await self._generate_structured(
            model=self.settings.gemini_pitch_model,
            system_prompt=system_prompt,
            user_content=json.dumps(payload, ensure_ascii=False),
            response_schema=PitchOutput,
            temperature=0.5,
        )

        # Anti-hallucination guard: enforce matched_video_url comes from snapshot videos
        if valid_urls and result.matched_video_url not in valid_urls:
            logger.warning(
                "Gemini returned unmatched video URL %r; falling back to %s",
                result.matched_video_url,
                valid_urls[0],
            )
            result.matched_video_url = valid_urls[0]

        return result

    async def generate_followup(
        self,
        advertiser: Advertiser,
        primary_email: OutreachEmail,
        snapshot: ChannelSnapshot | None = None,
        media_kit_url_override: str | None = None,
    ) -> FollowUpOutput:
        """Generate a short follow-up email for an unanswered pitch."""
        system_prompt = self._load_prompt("followup_writer.txt")
        effective_media_kit_url = media_kit_url_override or self.settings.media_kit_url
        payload: dict[str, Any] = {
            "channel": {
                "name": self.settings.channel_name,
                "sender_name": self.settings.sender_name,
                "sender_role": self.settings.sender_role,
                "media_kit_url": effective_media_kit_url,
                "subscribers": snapshot.subscribers if snapshot else None,
                "avg_views_10": snapshot.avg_views_10 if snapshot else None,
            },
            "advertiser": {
                "brand_name": advertiser.brand_name,
                "domain": advertiser.domain,
                "integration_context": advertiser.integration_context,
            },
            "primary_email": {
                "subject": primary_email.subject,
                "body_html": primary_email.body_html,
                "sent_at": primary_email.sent_at.isoformat() if primary_email.sent_at else None,
            },
        }
        return await self._generate_structured(
            model=self.settings.gemini_pitch_model,
            system_prompt=system_prompt,
            user_content=json.dumps(payload, ensure_ascii=False),
            response_schema=FollowUpOutput,
            temperature=0.4,
        )

    async def aclose(self) -> None:
        """Close underlying async Gemini HTTP resources if initialized."""
        if self._client is not None:
            try:
                await self._client.aio.aclose()
            except Exception as exc:
                logger.debug("Error closing Gemini async client: %s", exc)
