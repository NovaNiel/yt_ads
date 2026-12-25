"""Tests for Module 1: YouTubeStatsService."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.services.youtube_stats import (
    YouTubeStatsService,
    is_short_video,
    parse_iso8601_duration,
)


def test_parse_iso8601_duration() -> None:
    assert parse_iso8601_duration("PT45S") == 45
    assert parse_iso8601_duration("PT12M34S") == 754
    assert parse_iso8601_duration("PT1H2M3S") == 3723
    assert parse_iso8601_duration("P1DT10S") == 86410
    assert parse_iso8601_duration("") == 0
    assert parse_iso8601_duration(None) == 0


def test_is_short_video() -> None:
    assert is_short_video("Quick tip", "desc", [], 55) is True
    assert is_short_video("Quick tip #shorts", "desc", [], 90) is True
    assert is_short_video("Deep Dive Python", "desc", ["python"], 900) is False


class _FakeExec:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def execute(self) -> dict[str, Any]:
        return self._payload


class _FakeYouTubeAPI:
    def channels(self) -> Any:
        api = MagicMock()
        api.list.return_value = _FakeExec(
            {
                "items": [
                    {
                        "id": "UC_MY_CHANNEL_1234567890",
                        "snippet": {"title": "DevTech Lab"},
                        "statistics": {"subscriberCount": "85000"},
                        "contentDetails": {"relatedPlaylists": {"uploads": "UU_UPLOADS"}},
                    }
                ]
            }
        )
        return api

    def playlistItems(self) -> Any:
        api = MagicMock()
        api.list.return_value = _FakeExec(
            {
                "items": [
                    {"contentDetails": {"videoId": "vid_short"}},
                    {"contentDetails": {"videoId": "vid_long_1"}},
                    {"contentDetails": {"videoId": "vid_long_2"}},
                ]
            }
        )
        return api

    def videos(self) -> Any:
        api = MagicMock()
        api.list.return_value = _FakeExec(
            {
                "items": [
                    {
                        "id": "vid_short",
                        "snippet": {"title": "Fast Tip #shorts", "description": "", "tags": []},
                        "statistics": {"viewCount": "500000"},
                        "contentDetails": {"duration": "PT30S"},
                    },
                    {
                        "id": "vid_long_1",
                        "snippet": {
                            "title": "FastAPI Production Guide",
                            "description": "Full guide",
                            "tags": ["python", "fastapi"],
                            "publishedAt": "2026-12-01T10:00:00Z",
                        },
                        "statistics": {"viewCount": "20000"},
                        "contentDetails": {"duration": "PT15M10S"},
                    },
                    {
                        "id": "vid_long_2",
                        "snippet": {
                            "title": "Docker Deep Dive",
                            "description": "Containers",
                            "tags": ["docker"],
                            "publishedAt": "2026-11-20T10:00:00Z",
                        },
                        "statistics": {"viewCount": "10000"},
                        "contentDetails": {"duration": "PT20M00S"},
                    },
                ]
            }
        )
        return api


class _FakeYouTubeAnalyticsAPI:
    def reports(self) -> Any:
        api = MagicMock()

        def _query(**kwargs: Any) -> _FakeExec:
            dims = kwargs.get("dimensions", "")
            if dims == "":
                return _FakeExec({"rows": [[150000, 48.5]]})
            if dims == "country":
                return _FakeExec({"rows": [["RU", 90000], ["KZ", 15000], ["DE", 12000]]})
            if dims == "ageGroup,gender":
                return _FakeExec(
                    {
                        "rows": [
                            ["age25-34", "male", 45.0],
                            ["age25-34", "female", 15.0],
                            ["age18-24", "male", 30.0],
                            ["age18-24", "female", 10.0],
                        ]
                    }
                )
            return _FakeExec({"rows": []})

        api.query.side_effect = _query
        return api


@pytest.mark.asyncio
async def test_collect_and_save_snapshot_excludes_shorts(
    test_settings: Settings,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fake_auth = MagicMock()
    fake_auth.get_credentials.return_value = MagicMock()

    def _factory(api_name: str, version: str, creds: Any) -> Any:
        if api_name == "youtube":
            return _FakeYouTubeAPI()
        return _FakeYouTubeAnalyticsAPI()

    service = YouTubeStatsService(test_settings, fake_auth, service_factory=_factory)

    async with db_session_factory() as session:
        snap = await service.collect_and_save_snapshot(session)

    assert snap.subscribers == 85000
    # Shorts (500k views) excluded from avg_views_10 -> avg of (20000 + 10000) / 2 = 15000
    assert snap.avg_views_10 == 15000
    assert len(snap.top_videos_json) == 2
    assert all(v["video_id"] != "vid_short" for v in snap.top_videos_json)

    p28 = snap.demographics_json["period_28d"]
    assert p28["views"] == 150000
    assert p28["average_view_percentage"] == 48.5
    assert p28["top_countries"][0]["country"] == "RU"
    assert p28["gender"]["male"] == 75.0
    assert p28["age_group"]["age25-34"] == 60.0
