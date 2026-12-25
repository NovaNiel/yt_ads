"""Module 2: Competitor Sponsor Scraper & Contact Discovery."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import Advertiser, AdvertiserStatus, Competitor, ScrapedVideo
from app.services.gemini_agent import GeminiAgentService
from app.services.google_auth import GoogleAuthManager

logger = logging.getLogger(__name__)

EXCLUDED_DOMAINS: set[str] = {
    "youtube.com",
    "youtu.be",
    "t.me",
    "telegram.me",
    "telegram.org",
    "instagram.com",
    "vk.com",
    "vk.ru",
    "tiktok.com",
    "twitter.com",
    "x.com",
    "facebook.com",
    "fb.com",
    "discord.gg",
    "discord.com",
    "boosty.to",
    "patreon.com",
    "twitch.tv",
    "donationalerts.com",
    "donatepay.ru",
    "open.spotify.com",
    "spotify.com",
    "music.apple.com",
    "podcasts.apple.com",
    "soundcloud.com",
    "music.yandex.ru",
    "dzen.ru",
    "zen.yandex.ru",
    "rutube.ru",
    "linkedin.com",
    "pinterest.com",
    "reddit.com",
    "github.com",
    "google.com",
    "drive.google.com",
    "docs.google.com",
    "forms.gle",
    "apps.apple.com",
    "play.google.com",
    "habr.com",
    "vc.ru",
    "ok.ru",
}

SHORTENER_DOMAINS: set[str] = {
    "bit.ly",
    "clck.ru",
    "vk.cc",
    "goo.su",
    "tinyurl.com",
    "t.co",
    "ow.ly",
    "buff.ly",
    "rebrand.ly",
    "shorturl.at",
    "cutt.ly",
    "is.gd",
    "rb.gy",
    "fas.st",
    "ya.cc",
    "l.link",
    "u.to",
    "shor.by",
    "taplink.cc",
    "linktr.ee",
}

FREE_EMAIL_DOMAINS: set[str] = {
    "gmail.com",
    "yandex.ru",
    "ya.ru",
    "mail.ru",
    "bk.ru",
    "inbox.ru",
    "list.ru",
    "rambler.ru",
    "outlook.com",
    "hotmail.com",
    "yahoo.com",
    "icloud.com",
    "proton.me",
    "protonmail.com",
}

TRACKING_QUERY_PARAMS: set[str] = {
    "ref",
    "fbclid",
    "gclid",
    "yclid",
    "ymclid",
    "msclkid",
    "erid",
    "sub_id",
    "aff_id",
    "partner_id",
    "promo",
    "from",
    "referrer",
    "referrer_id",
    "ad_id",
    "campaign",
}

_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)
_ERID_RE = re.compile(r"\berid\s*[:=]\s*[A-Za-z0-9_-]{4,}", re.IGNORECASE)
_PROMO_RE = re.compile(
    r"(?:промокод|promo\s*code|промо-код|скидк[аиу]|coupon|реклама\s*[:.]|инн\s*\d{10,12})",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,24}")
_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$")

_JUNK_EMAIL_DOMAINS: set[str] = {
    "example.com",
    "example.org",
    "example.net",
    "domain.com",
    "sentry.io",
    "wixpress.com",
    "w3.org",
    "schema.org",
}
_JUNK_EMAIL_PREFIXES: set[str] = {
    "noreply",
    "no-reply",
    "donotreply",
    "do-not-reply",
    "mailer-daemon",
    "postmaster",
    "abuse",
    "privacy",
    "legal",
    "security",
    "hr",
    "jobs",
    "career",
    "careers",
    "support",
    "help",
}
_ASSET_EXTENSIONS: tuple[str, ...] = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".webp",
    ".ico",
    ".css",
    ".js",
    ".woff",
    ".woff2",
    ".ttf",
    ".pdf",
)
_PREFERRED_EMAIL_PREFIXES: dict[str, int] = {
    "pr": 100,
    "marketing": 95,
    "ads": 95,
    "advert": 92,
    "advertising": 92,
    "collab": 90,
    "collaboration": 90,
    "partners": 90,
    "partnership": 90,
    "partner": 88,
    "brand": 85,
    "media": 85,
    "press": 82,
    "promo": 80,
    "influence": 80,
    "influencer": 80,
    "business": 75,
    "bd": 72,
    "hello": 65,
    "info": 60,
    "contact": 60,
    "office": 50,
    "team": 50,
    "hi": 45,
}

_CONTACT_PATHS: tuple[str, ...] = (
    "/contacts",
    "/contact",
    "/about",
    "/press",
    "/partners",
    "/pr",
    "/",
)


def clean_url(url: str) -> str:
    """Normalize URL and strip UTM and affiliate tracking parameters."""
    raw = url.strip().rstrip(".,;!)")
    if not raw:
        return ""
    if not re.match(r"^https?://", raw, re.IGNORECASE):
        raw = f"https://{raw}"

    parts = urlsplit(raw)
    netloc = parts.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]

    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_QUERY_PARAMS
    ]
    clean_query = urlencode(filtered_query)
    path = parts.path or "/"
    if path == "/" and not clean_query:
        path = ""
    return urlunsplit((parts.scheme.lower(), netloc, path, clean_query, ""))


def _is_excluded_domain(domain: str) -> bool:
    return any(
        domain == excluded or domain.endswith(f".{excluded}")
        for excluded in EXCLUDED_DOMAINS
    )


def extract_domain(url: str | None) -> str | None:
    """Extract normalized root/host domain from URL, excluding social/creator platforms."""
    if not url:
        return None
    raw = url.strip()
    if not raw:
        return None
    if not re.match(r"^https?://", raw, re.IGNORECASE):
        raw = f"https://{raw}"

    parts = urlsplit(raw)
    host = parts.netloc.split("@")[-1].split(":")[0].lower().strip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host or not _DOMAIN_RE.match(host):
        return None
    if _is_excluded_domain(host):
        return None
    return host


def has_sponsor_signals(description: str | None) -> bool:
    """Return True if a YouTube video description contains sponsor indicators."""
    if not description:
        return False
    if _ERID_RE.search(description):
        return True
    if _PROMO_RE.search(description):
        return True
    for raw_url in _URL_RE.findall(description):
        domain = extract_domain(raw_url)
        if domain is not None:
            return True
    return False


def extract_and_rank_emails(
    html_or_text: str,
    target_domain: str | None = None,
) -> str | None:
    """Extract candidate emails from HTML or text and pick the best B2B contact email."""
    if not html_or_text:
        return None

    candidates: set[str] = set()
    soup = BeautifulSoup(html_or_text, "html.parser")
    for tag in soup.select("a[href^='mailto:']"):
        href = str(tag.get("href", ""))
        email_part = href.split(":", 1)[1].split("?", 1)[0].strip()
        if email_part:
            candidates.add(email_part.lower())

    visible_text = soup.get_text(" ", strip=True)
    for source in (visible_text, html_or_text):
        for match in _EMAIL_RE.findall(source):
            candidates.add(match.lower())

    scored: list[tuple[int, str]] = []
    for email in candidates:
        if "@" not in email or email.endswith(_ASSET_EXTENSIONS):
            continue
        local, dom = email.rsplit("@", 1)
        if dom in _JUNK_EMAIL_DOMAINS:
            continue
        if local in _JUNK_EMAIL_PREFIXES:
            continue

        score = _PREFERRED_EMAIL_PREFIXES.get(local, 20)
        if target_domain and (dom == target_domain or dom.endswith(f".{target_domain}")):
            score += 50
        scored.append((score, email))

    if not scored:
        return None
    scored.sort(key=lambda item: (-item[0], item[1]))
    return scored[0][1]


def _parse_competitor_identifier(identifier: str) -> tuple[str | None, str | None]:
    """Return (handle, channel_id) extracted from handle, UC-id, or YouTube URL."""
    ident = identifier.strip()
    if "youtube.com/" in ident:
        path = urlsplit(ident).path.strip("/")
        if path.startswith("@"):
            return f"@{path[1:].split('/')[0]}", None
        if path.startswith("channel/"):
            return None, path.split("/", 1)[1].split("/")[0]
    if ident.startswith("@"):
        return ident, None
    if ident.startswith("UC") and len(ident) >= 20:
        return None, ident
    return f"@{ident}", None


class LeadScraperService:
    """Discovers sponsor brands from competitor video descriptions and crawls contact emails."""

    def __init__(
        self,
        settings: Settings,
        auth_manager: GoogleAuthManager,
        gemini_agent: GeminiAgentService,
        http_client: httpx.AsyncClient | None = None,
        service_factory: Callable[[str, str, Any], Any] | None = None,
    ) -> None:
        self.settings = settings
        self.auth_manager = auth_manager
        self.gemini_agent = gemini_agent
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
        self._service_factory = service_factory or self._default_build_service

    @staticmethod
    def _default_build_service(api_name: str, version: str, credentials: Any) -> Any:
        from googleapiclient.discovery import build

        return build(api_name, version, credentials=credentials, cache_discovery=False)

    async def aclose(self) -> None:
        if self._owns_http_client:
            await self._http_client.aclose()

    async def sync_competitors_from_config(
        self,
        session: AsyncSession,
    ) -> list[Competitor]:
        """Ensure all COMPETITOR_CHANNELS from config exist in the competitors table."""
        identifiers = self.settings.competitor_channels_list
        if identifiers:
            existing_result = await session.execute(select(Competitor))
            existing_map = {c.identifier: c for c in existing_result.scalars().all()}
            created = False
            for ident in identifiers:
                if ident not in existing_map:
                    session.add(Competitor(identifier=ident, is_active=True))
                    created = True
            if created:
                await session.commit()

        active_result = await session.execute(
            select(Competitor).where(Competitor.is_active.is_(True)).order_by(Competitor.id)
        )
        return list(active_result.scalars().all())

    async def resolve_competitor_channel(
        self,
        identifier: str,
    ) -> tuple[str, str, str]:
        """Resolve @handle or UC-id into (channel_id, uploads_playlist_id, title)."""
        return await asyncio.to_thread(self._resolve_competitor_sync, identifier)

    def _resolve_competitor_sync(self, identifier: str) -> tuple[str, str, str]:
        creds = self.auth_manager.get_credentials()
        youtube = self._service_factory("youtube", "v3", creds)

        handle, channel_id = _parse_competitor_identifier(identifier)
        kwargs: dict[str, Any] = {"part": "snippet,contentDetails"}
        if channel_id:
            kwargs["id"] = channel_id
        elif handle:
            kwargs["forHandle"] = handle

        resp = youtube.channels().list(**kwargs).execute()
        items = resp.get("items", [])
        if not items:
            raise ValueError(f"Competitor YouTube channel not found: {identifier}")

        item = items[0]
        resolved_id = item["id"]
        title = item.get("snippet", {}).get("title", identifier)
        uploads_id = (
            item.get("contentDetails", {})
            .get("relatedPlaylists", {})
            .get("uploads", "")
        )
        if not uploads_id:
            raise ValueError(f"No uploads playlist found for competitor: {identifier}")
        return resolved_id, uploads_id, title

    async def fetch_competitor_videos(
        self,
        uploads_playlist_id: str,
        limit: int = 25,
    ) -> list[dict[str, str]]:
        """Fetch recent video metadata + descriptions via playlistItems.list -> videos.list."""
        return await asyncio.to_thread(
            self._fetch_competitor_videos_sync,
            uploads_playlist_id,
            limit,
        )

    def _fetch_competitor_videos_sync(
        self,
        uploads_playlist_id: str,
        limit: int,
    ) -> list[dict[str, str]]:
        creds = self.auth_manager.get_credentials()
        youtube = self._service_factory("youtube", "v3", creds)

        playlist_resp = (
            youtube.playlistItems()
            .list(
                part="contentDetails",
                playlistId=uploads_playlist_id,
                maxResults=min(limit, 50),
            )
            .execute()
        )
        video_ids = [
            item["contentDetails"]["videoId"]
            for item in playlist_resp.get("items", [])
            if item.get("contentDetails", {}).get("videoId")
        ]
        if not video_ids:
            return []

        videos_resp = (
            youtube.videos()
            .list(
                part="snippet",
                id=",".join(video_ids[:limit]),
            )
            .execute()
        )
        results: list[dict[str, str]] = []
        for item in videos_resp.get("items", []):
            vid = item["id"]
            snippet = item.get("snippet", {})
            results.append(
                {
                    "video_id": vid,
                    "title": snippet.get("title", ""),
                    "url": f"https://www.youtube.com/watch?v={vid}",
                    "description": snippet.get("description", ""),
                }
            )
        return results

    async def resolve_final_url(self, url: str) -> str:
        """Follow redirects on shortened or affiliate URLs and clean tracking params."""
        cleaned = clean_url(url)
        if not cleaned:
            return ""

        host = urlsplit(cleaned).netloc.lower()
        should_resolve = host in SHORTENER_DOMAINS or "utm_" in url.lower() or "ref" in url.lower()
        if not should_resolve:
            return cleaned

        try:
            resp = await self._http_client.head(cleaned)
            if resp.status_code >= 400 or str(resp.url) == cleaned:
                async with self._http_client.stream("GET", cleaned) as get_resp:
                    final = str(get_resp.url)
            else:
                final = str(resp.url)
            return clean_url(final) or cleaned
        except Exception as exc:
            logger.debug("Redirect resolution failed for %s: %s", cleaned, exc)
            return cleaned

    async def find_contact_email_on_website(self, domain: str) -> str | None:
        """Crawl /contacts, /about, /press and home page of an advertiser domain for B2B email."""
        for scheme in ("https", "http"):
            any_success = False
            for path in _CONTACT_PATHS:
                url = f"{scheme}://{domain}{path}"
                try:
                    resp = await self._http_client.get(url)
                    if resp.status_code >= 400:
                        continue
                    any_success = True
                    content_type = resp.headers.get("content-type", "").lower()
                    if "text/html" not in content_type and "text/plain" not in content_type:
                        continue
                    email = extract_and_rank_emails(resp.text, target_domain=domain)
                    if email:
                        return email
                except Exception as exc:
                    logger.debug("Failed fetching %s: %s", url, exc)
            if any_success:
                break
        return None

    async def scrape_competitor(
        self,
        session: AsyncSession,
        competitor: Competitor,
        limit: int = 25,
    ) -> list[Advertiser]:
        """Scrape latest videos of a competitor and persist newly discovered advertisers."""
        if not competitor.uploads_playlist_id:
            resolved_id, uploads_id, title = await self.resolve_competitor_channel(
                competitor.identifier
            )
            competitor.resolved_channel_id = resolved_id
            competitor.uploads_playlist_id = uploads_id
            competitor.title = title
            await session.commit()

        videos = await self.fetch_competitor_videos(
            competitor.uploads_playlist_id,
            limit=limit,
        )
        if not videos:
            competitor.last_scraped_at = datetime.now(timezone.utc)
            await session.commit()
            return []

        fetched_ids = [v["video_id"] for v in videos]
        existing_res = await session.execute(
            select(ScrapedVideo.video_id).where(ScrapedVideo.video_id.in_(fetched_ids))
        )
        already_scraped = set(existing_res.scalars().all())

        new_advertisers: list[Advertiser] = []
        for video in videos:
            vid = video["video_id"]
            if vid in already_scraped:
                continue

            flagged = has_sponsor_signals(video["description"])
            scraped_row = ScrapedVideo(
                video_id=vid,
                competitor_id=competitor.id,
                title=video["title"][:500],
                url=video["url"][:512],
                description=video["description"],
                has_sponsor_signals=flagged,
            )
            session.add(scraped_row)
            await session.commit()

            if not flagged:
                continue

            try:
                extracted = await self.gemini_agent.extract_sponsors(
                    video_title=video["title"],
                    description=video["description"],
                )
            except Exception as exc:
                logger.warning("Gemini sponsor extraction failed for video %s: %s", vid, exc)
                continue

            for sponsor in extracted.sponsors:
                advertiser = await self._upsert_sponsor(
                    session=session,
                    brand_name=sponsor.brand_name,
                    website_url=sponsor.website_url,
                    contact_email=sponsor.contact_email,
                    integration_context=sponsor.integration_context,
                    source_video_url=video["url"],
                )
                if advertiser is not None:
                    new_advertisers.append(advertiser)

        competitor.last_scraped_at = datetime.now(timezone.utc)
        await session.commit()
        return new_advertisers

    async def _upsert_sponsor(
        self,
        session: AsyncSession,
        brand_name: str,
        website_url: str | None,
        contact_email: str | None,
        integration_context: str,
        source_video_url: str,
    ) -> Advertiser | None:
        resolved_url = await self.resolve_final_url(website_url) if website_url else ""
        domain = extract_domain(resolved_url)

        normalized_email = contact_email.strip().lower() if contact_email else None
        if normalized_email and "@" not in normalized_email:
            normalized_email = None

        if not domain and normalized_email:
            email_domain = normalized_email.rsplit("@", 1)[1]
            if email_domain not in FREE_EMAIL_DOMAINS:
                domain = extract_domain(f"https://{email_domain}")
                if domain and not resolved_url:
                    resolved_url = f"https://{domain}"

        if not domain:
            logger.debug("Skipping sponsor %r: unable to determine domain", brand_name)
            return None

        existing_res = await session.execute(
            select(Advertiser).where(Advertiser.domain == domain)
        )
        existing = existing_res.scalar_one_or_none()
        if existing is not None:
            if not existing.contact_email:
                discovered = normalized_email or await self.find_contact_email_on_website(domain)
                if discovered:
                    existing.contact_email = discovered
                    await session.commit()
            return None

        final_email = normalized_email or await self.find_contact_email_on_website(domain)
        advertiser = Advertiser(
            brand_name=brand_name.strip()[:255],
            domain=domain[:255],
            website_url=(resolved_url or f"https://{domain}")[:1024],
            contact_email=final_email[:320] if final_email else None,
            source_video_url=source_video_url[:512],
            integration_context=integration_context,
            status=AdvertiserStatus.NEW.value,
        )
        session.add(advertiser)
        await session.commit()
        await session.refresh(advertiser)
        logger.info(
            "Discovered new advertiser id=%s brand=%r domain=%s email=%s",
            advertiser.id,
            advertiser.brand_name,
            advertiser.domain,
            advertiser.contact_email,
        )
        return advertiser

    async def scrape_all_competitors(self, session: AsyncSession) -> list[Advertiser]:
        """Sync competitors from config and scrape all active channels."""
        competitors = await self.sync_competitors_from_config(session)
        discovered: list[Advertiser] = []
        for competitor in competitors:
            try:
                found = await self.scrape_competitor(session, competitor)
                discovered.extend(found)
            except Exception as exc:
                logger.exception(
                    "Failed scraping competitor %s: %s",
                    competitor.identifier,
                    exc,
                )
        return discovered
