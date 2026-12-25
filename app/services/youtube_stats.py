"""Module 1: YouTube Channel Analytics & Video Metadata Collection."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import ChannelSnapshot
from app.schemas import ChannelAnalyticsData, CountryShare, PeriodAnalytics, VideoInfo
from app.services.google_auth import GoogleAuthManager

logger = logging.getLogger(__name__)

_ISO_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$"
)


def parse_iso8601_duration(duration: str | None) -> int:
    """Convert YouTube ISO-8601 duration string (e.g., PT12M34S) to seconds."""
    if not duration:
        return 0
    match = _ISO_DURATION_RE.match(duration.strip())
    if not match:
        return 0
    days = int(match.group("days") or 0)
    hours = int(match.group("hours") or 0)
    minutes = int(match.group("minutes") or 0)
    seconds = int(match.group("seconds") or 0)
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def is_short_video(
    title: str,
    description: str,
    tags: list[str],
    duration_seconds: int,
    max_short_seconds: int = 60,
) -> bool:
    """Determine whether a video is likely a YouTube Short."""
    if 0 < duration_seconds <= max_short_seconds:
        return True
    combined_tags = " ".join(tags).lower()
    text = f"{title} {description} {combined_tags}".lower()
    return "#shorts" in text or "#short" in text


class YouTubeStatsService:
    """Collects YouTube Data API v3 and YouTube Analytics API v2 metrics for the owner's channel."""

    def __init__(
        self,
        settings: Settings,
        auth_manager: GoogleAuthManager,
        service_factory: Callable[[str, str, Any], Any] | None = None,
    ) -> None:
        self.settings = settings
        self.auth_manager = auth_manager
        self._service_factory = service_factory or self._default_build_service

    @staticmethod
    def _default_build_service(api_name: str, version: str, credentials: Any) -> Any:
        return build(api_name, version, credentials=credentials, cache_discovery=False)

    async def fetch_channel_analytics(
        self,
        channel_id: str | None = None,
    ) -> ChannelAnalyticsData:
        """Fetch current channel stats, recent long-form videos, and 28/90-day analytics."""
        target_channel_id = (channel_id if channel_id is not None else self.settings.youtube_channel_id).strip()
        return await asyncio.to_thread(self._fetch_sync, target_channel_id)

    def _fetch_sync(self, channel_id: str) -> ChannelAnalyticsData:
        creds = self.auth_manager.get_credentials()
        youtube = self._service_factory("youtube", "v3", creds)
        yt_analytics = self._service_factory("youtubeAnalytics", "v2", creds)

        channel_kwargs: dict[str, Any] = {
            "part": "snippet,statistics,contentDetails",
        }
        if channel_id:
            channel_kwargs["id"] = channel_id
        else:
            channel_kwargs["mine"] = True

        channel_resp = youtube.channels().list(**channel_kwargs).execute()
        items = channel_resp.get("items", [])
        if not items:
            raise RuntimeError(
                f"YouTube channel not found for identifier={channel_id or 'mine'}."
            )

        channel_item = items[0]
        resolved_channel_id = channel_item["id"]
        channel_title = channel_item.get("snippet", {}).get("title", "")
        subscribers = int(channel_item.get("statistics", {}).get("subscriberCount", 0) or 0)
        uploads_playlist_id = (
            channel_item.get("contentDetails", {})
            .get("relatedPlaylists", {})
            .get("uploads")
        )

        all_videos = self._fetch_recent_videos(youtube, uploads_playlist_id)
        long_form_videos = [
            v
            for v in all_videos
            if not v["_is_short"]
        ]

        pool_for_avg = long_form_videos[:10] if long_form_videos else all_videos[:10]
        avg_views_10 = (
            round(sum(v["info"].views for v in pool_for_avg) / len(pool_for_avg))
            if pool_for_avg
            else 0
        )

        selected_videos = long_form_videos[:15] if long_form_videos else all_videos[:15]
        top_videos_json = [v["info"].model_dump() for v in selected_videos]

        # YouTube Analytics API has a ~2 day reporting lag
        end_dt = date.today() - timedelta(days=2)
        period_28 = self._fetch_period_analytics(
            yt_analytics,
            resolved_channel_id,
            days=28,
            end_dt=end_dt,
        )
        period_90 = self._fetch_period_analytics(
            yt_analytics,
            resolved_channel_id,
            days=90,
            end_dt=end_dt,
        )

        demographics_json: dict[str, Any] = {
            "channel_title": channel_title,
            "period_28d": period_28.model_dump(),
            "period_90d": period_90.model_dump(),
        }

        return ChannelAnalyticsData(
            channel_id=resolved_channel_id,
            channel_title=channel_title,
            subscribers=subscribers,
            avg_views_10=avg_views_10,
            demographics_json=demographics_json,
            top_videos_json=top_videos_json,
        )

    def _fetch_recent_videos(
        self,
        youtube: Any,
        uploads_playlist_id: str | None,
    ) -> list[dict[str, Any]]:
        if not uploads_playlist_id:
            return []

        playlist_resp = (
            youtube.playlistItems()
            .list(
                part="contentDetails",
                playlistId=uploads_playlist_id,
                maxResults=50,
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
                part="snippet,statistics,contentDetails",
                id=",".join(video_ids[:50]),
            )
            .execute()
        )

        results: list[dict[str, Any]] = []
        for item in videos_resp.get("items", []):
            snippet = item.get("snippet", {})
            statistics = item.get("statistics", {})
            content_details = item.get("contentDetails", {})

            vid = item["id"]
            title = snippet.get("title", "")
            description = snippet.get("description", "")
            tags = list(snippet.get("tags", []) or [])
            duration_sec = parse_iso8601_duration(content_details.get("duration"))
            views = int(statistics.get("viewCount", 0) or 0)

            short_flag = is_short_video(
                title=title,
                description=description,
                tags=tags,
                duration_seconds=duration_sec,
            )
            info = VideoInfo(
                video_id=vid,
                title=title,
                url=f"https://www.youtube.com/watch?v={vid}",
                views=views,
                tags=tags[:15],
                duration_seconds=duration_sec,
                published_at=snippet.get("publishedAt"),
            )
            results.append({"info": info, "_is_short": short_flag})

        return results

    def _fetch_period_analytics(
        self,
        yt_analytics: Any,
        channel_id: str,
        days: int,
        end_dt: date,
    ) -> PeriodAnalytics:
        start_dt = end_dt - timedelta(days=days - 1)
        start_str = start_dt.isoformat()
        end_str = end_dt.isoformat()
        ids = f"channel=={channel_id}" if channel_id else "channel==MINE"

        views = 0
        avg_view_pct = 0.0
        top_countries: list[CountryShare] = []
        gender_map: dict[str, float] = {}
        age_map: dict[str, float] = {}

        # 1. Core views & retention
        try:
            overview_resp = (
                yt_analytics.reports()
                .query(
                    ids=ids,
                    startDate=start_str,
                    endDate=end_str,
                    metrics="views,averageViewPercentage",
                )
                .execute()
            )
            rows = overview_resp.get("rows", [])
            if rows:
                views = int(rows[0][0] or 0)
                avg_view_pct = round(float(rows[0][1] or 0.0), 2)
        except HttpError as exc:
            logger.warning("YouTube Analytics overview query failed (%sd): %s", days, exc)

        # 2. Top 5 countries
        try:
            country_resp = (
                yt_analytics.reports()
                .query(
                    ids=ids,
                    startDate=start_str,
                    endDate=end_str,
                    metrics="views",
                    dimensions="country",
                    sort="-views",
                    maxResults=5,
                )
                .execute()
            )
            rows = country_resp.get("rows", [])
            total_for_share = views or sum(int(r[1] or 0) for r in rows) or 1
            for row in rows:
                c_code = str(row[0])
                c_views = int(row[1] or 0)
                top_countries.append(
                    CountryShare(
                        country=c_code,
                        views=c_views,
                        share_percent=round(c_views / total_for_share * 100.0, 2),
                    )
                )
        except HttpError as exc:
            logger.warning("YouTube Analytics country query failed (%sd): %s", days, exc)

        # 3. Age & gender demographics
        try:
            demo_resp = (
                yt_analytics.reports()
                .query(
                    ids=ids,
                    startDate=start_str,
                    endDate=end_str,
                    metrics="viewerPercentage",
                    dimensions="ageGroup,gender",
                    sort="ageGroup,gender",
                )
                .execute()
            )
            for row in demo_resp.get("rows", []):
                age_group = str(row[0])
                gender = str(row[1])
                pct = float(row[2] or 0.0)
                gender_map[gender] = round(gender_map.get(gender, 0.0) + pct, 2)
                age_map[age_group] = round(age_map.get(age_group, 0.0) + pct, 2)
        except HttpError as exc:
            logger.warning("YouTube Analytics demographics query failed (%sd): %s", days, exc)

        return PeriodAnalytics(
            days=days,
            start_date=start_str,
            end_date=end_str,
            views=views,
            average_view_percentage=avg_view_pct,
            top_countries=top_countries,
            gender=gender_map,
            age_group=age_map,
        )

    async def collect_and_save_snapshot(self, session: AsyncSession) -> ChannelSnapshot:
        """Fetch fresh channel analytics and persist a ChannelSnapshot row."""
        data = await self.fetch_channel_analytics()
        snapshot = ChannelSnapshot(
            subscribers=data.subscribers,
            avg_views_10=data.avg_views_10,
            demographics_json=data.demographics_json,
            top_videos_json=data.top_videos_json,
        )
        session.add(snapshot)
        await session.commit()
        await session.refresh(snapshot)
        logger.info(
            "Saved channel snapshot id=%s (subscribers=%s, avg_views_10=%s, videos=%s)",
            snapshot.id,
            snapshot.subscribers,
            snapshot.avg_views_10,
            len(snapshot.top_videos_json),
        )
        return snapshot

    async def get_latest_snapshot(self, session: AsyncSession) -> ChannelSnapshot | None:
        """Return the most recent ChannelSnapshot or None."""
        stmt = (
            select(ChannelSnapshot)
            .order_by(desc(ChannelSnapshot.created_at), desc(ChannelSnapshot.id))
            .limit(1)
        )
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    async def ensure_fresh_snapshot(
        self,
        session: AsyncSession,
        max_age_days: int = 7,
    ) -> ChannelSnapshot:
        """Return latest snapshot if fresh enough, otherwise collect a new one."""
        latest = await self.get_latest_snapshot(session)
        if latest is not None:
            created = latest.created_at
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) - created < timedelta(days=max_age_days):
                return latest
        return await self.collect_and_save_snapshot(session)
