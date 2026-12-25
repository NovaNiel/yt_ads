"""Open-Web AI Brand Discovery Service using Gemini Google Search Grounding."""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import (
    Advertiser,
    AdvertiserStatus,
    ChannelSnapshot,
    DiscoverySource,
)
from app.services.gemini_agent import GeminiAgentService
from app.services.lead_scraper import (
    FREE_EMAIL_DOMAINS,
    LeadScraperService,
    clean_url,
    extract_domain,
)

logger = logging.getLogger(__name__)

MEDIA_AND_DIRECTORY_DOMAINS: set[str] = {
    "techcrunch.com",
    "crunchbase.com",
    "producthunt.com",
    "wikipedia.org",
    "en.wikipedia.org",
    "ru.wikipedia.org",
    "forbes.com",
    "forbes.ru",
    "rbc.ru",
    "kommersant.ru",
    "tass.ru",
    "ria.ru",
    "medium.com",
    "substack.com",
    "g2.com",
    "capterra.com",
    "trustpilot.com",
    "bloomberg.com",
    "reuters.com",
    "wired.com",
    "theverge.com",
    "inc.com",
    "hh.ru",
    "indeed.com",
    "glassdoor.com",
    "ycombinator.com",
    "news.ycombinator.com",
    "angel.co",
    "wellfound.com",
    "alternativeto.net",
    "sourceforge.net",
    "cnews.ru",
    "tproger.ru",
    "ixbt.com",
    "3dnews.ru",
    "dtf.ru",
    "spark.ru",
    "dev.to",
    "hashnode.com",
}


def extract_brand_domain(url: str | None) -> str | None:
    """Extract normalized domain while rejecting social platforms, news sites, and directories."""
    domain = extract_domain(url)
    if not domain:
        return None
    if any(
        domain == blocked or domain.endswith(f".{blocked}")
        for blocked in MEDIA_AND_DIRECTORY_DOMAINS
    ):
        return None
    return domain


class WebResearchAgentService:
    """Finds prospective advertisers across the open web using Gemini Google Search grounding."""

    def __init__(
        self,
        settings: Settings,
        gemini_agent: GeminiAgentService,
        lead_scraper: LeadScraperService,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self.gemini_agent = gemini_agent
        self.lead_scraper = lead_scraper
        self._owns_http_client = http_client is None
        self._http_client = http_client or httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(10.0),
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (compatible; YouTubeAdsAgent/1.0; "
                    "+https://developers.google.com/youtube)"
                )
            },
        )

    async def aclose(self) -> None:
        if self._owns_http_client:
            await self._http_client.aclose()

    async def verify_website_reachable(self, domain: str) -> tuple[bool, str]:
        """Verify that a discovered brand domain resolves over HTTP(S)."""
        for scheme in ("https", "http"):
            candidate = f"{scheme}://{domain}"
            try:
                resp = await self._http_client.head(candidate)
                if resp.status_code in (405, 403, 501):
                    resp = await self._http_client.get(candidate)
                if resp.status_code < 500:
                    return True, clean_url(str(resp.url)) or candidate
            except Exception as exc:
                logger.debug("Reachability check failed for %s: %s", candidate, exc)
        return False, f"https://{domain}"

    def _build_research_prompt(
        self,
        snapshot: ChannelSnapshot | None,
        known_domains: list[str],
        custom_query: str | None,
        max_brands: int,
    ) -> str:
        top_countries: list[str] = []
        if snapshot and isinstance(snapshot.demographics_json, dict):
            p28 = snapshot.demographics_json.get("period_28d", {})
            for item in p28.get("top_countries", [])[:5]:
                if isinstance(item, dict) and item.get("country"):
                    top_countries.append(str(item["country"]))

        payload: dict[str, Any] = {
            "channel_name": self.settings.channel_name,
            "channel_niche": self.settings.channel_niche,
            "channel_language": self.settings.channel_language,
            "target_countries": top_countries or ["RU", "KZ", "US", "DE"],
            "subscribers": snapshot.subscribers if snapshot else None,
            "avg_views_10": snapshot.avg_views_10 if snapshot else None,
            "focus_topics": (
                [custom_query.strip()]
                if custom_query and custom_query.strip()
                else self.settings.web_research_topics_list
            ),
            "target_brand_count": max_brands,
            "already_known_domains": known_domains[:100],
        }
        return (
            "Найди в открытом интернете новые релевантные компании-рекламодатели, "
            "которым выгодно купить нативную интеграцию на следующем YouTube-канале:\n"
            + json.dumps(payload, ensure_ascii=False, indent=2)
        )

    async def discover_brands(
        self,
        session: AsyncSession,
        snapshot: ChannelSnapshot | None,
        custom_query: str | None = None,
        max_brands: int | None = None,
    ) -> list[Advertiser]:
        """Run open-web grounded discovery, verify domains, crawl contacts, and persist leads."""
        target_count = max_brands or self.settings.web_research_max_brands_per_run

        existing_domains_res = await session.execute(
            select(Advertiser.domain).order_by(desc(Advertiser.id)).limit(200)
        )
        known_domains = [d for d in existing_domains_res.scalars().all() if d]
        known_set = set(known_domains)

        user_prompt = self._build_research_prompt(
            snapshot=snapshot,
            known_domains=known_domains,
            custom_query=custom_query,
            max_brands=target_count,
        )

        research_text, grounding_sources = await self.gemini_agent.run_grounded_web_research(
            user_prompt=user_prompt,
        )
        parsed = await self.gemini_agent.parse_web_research_brands(
            research_text=research_text,
            grounding_sources=grounding_sources,
        )

        created_advertisers: list[Advertiser] = []
        for brand in parsed.brands:
            if len(created_advertisers) >= target_count:
                break

            raw_url = (brand.website_url or "").strip()
            cleaned_url = clean_url(raw_url) if raw_url else ""
            domain = extract_brand_domain(cleaned_url)

            normalized_email = (
                brand.contact_email.strip().lower()
                if brand.contact_email and "@" in brand.contact_email
                else None
            )
            if not domain and normalized_email:
                email_dom = normalized_email.rsplit("@", 1)[1]
                if email_dom not in FREE_EMAIL_DOMAINS:
                    domain = extract_brand_domain(f"https://{email_dom}")
                    if domain and not cleaned_url:
                        cleaned_url = f"https://{domain}"

            if not domain or domain in known_set:
                continue

            existing_res = await session.execute(
                select(Advertiser).where(Advertiser.domain == domain)
            )
            if existing_res.scalar_one_or_none() is not None:
                known_set.add(domain)
                continue

            reachable, final_url = await self.verify_website_reachable(domain)
            if not reachable:
                logger.info("Skipping unreachable web-discovered domain: %s", domain)
                continue

            final_email = normalized_email or await self.lead_scraper.find_contact_email_on_website(
                domain
            )
            evidence_parts = [f"Сигнал: {brand.sponsorship_signal}"]
            if brand.source_url:
                evidence_parts.append(f"Источник: {brand.source_url}")
            evidence_text = " | ".join(evidence_parts)

            advertiser = Advertiser(
                brand_name=brand.brand_name.strip()[:255],
                domain=domain[:255],
                website_url=(final_url or cleaned_url or f"https://{domain}")[:1024],
                contact_email=final_email[:320] if final_email else None,
                source_video_url=brand.source_url[:512] if brand.source_url else None,
                integration_context=brand.product_summary.strip(),
                discovery_source=DiscoverySource.WEB_RESEARCH.value,
                research_evidence=evidence_text,
                status=AdvertiserStatus.NEW.value,
            )
            session.add(advertiser)
            await session.commit()
            await session.refresh(advertiser)
            known_set.add(domain)
            created_advertisers.append(advertiser)
            logger.info(
                "Web research discovered new advertiser id=%s brand=%r domain=%s email=%s",
                advertiser.id,
                advertiser.brand_name,
                advertiser.domain,
                advertiser.contact_email,
            )

        return created_advertisers
