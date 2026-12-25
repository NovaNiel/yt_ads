"""Tests for SQLAlchemy ORM models, unique constraints, and Alembic migrations."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import (
    Advertiser,
    AdvertiserStatus,
    ChannelSnapshot,
    EmailStatus,
    OutreachEmail,
)


@pytest.mark.asyncio
async def test_advertiser_unique_domain_constraint(
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with db_session_factory() as session:
        session.add(
            Advertiser(
                brand_name="Brand One",
                domain="brand.io",
                status=AdvertiserStatus.NEW.value,
            )
        )
        await session.commit()

    async with db_session_factory() as session:
        session.add(
            Advertiser(
                brand_name="Brand Duplicate",
                domain="brand.io",
                status=AdvertiserStatus.NEW.value,
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()


@pytest.mark.asyncio
async def test_snapshot_and_outreach_relationship(
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with db_session_factory() as session:
        snap = ChannelSnapshot(
            subscribers=50000,
            avg_views_10=12000,
            demographics_json={"period_28d": {"views": 120000}},
            top_videos_json=[{"title": "Python Tips", "url": "https://www.youtube.com/watch?v=1"}],
        )
        adv = Advertiser(brand_name="Acme", domain="acme.dev", contact_email="ads@acme.dev")
        session.add_all([snap, adv])
        await session.flush()

        email = OutreachEmail(
            advertiser_id=adv.id,
            step=1,
            subject="Интеграция на DevTech",
            body_html="<p>Привет!</p>",
            status=EmailStatus.PENDING_APPROVAL.value,
        )
        session.add(email)
        await session.commit()
        assert snap.id is not None
        assert email.id is not None


def test_alembic_online_migration_sqlite(tmp_path: Path) -> None:
    project_root = Path(__file__).resolve().parent.parent
    db_path = tmp_path / "alembic_test.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path}"

    res = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"Alembic upgrade failed: {res.stderr}"
    assert db_path.exists()
