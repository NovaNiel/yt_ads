"""Add open-web brand discovery metadata and scoped Live Media Kit access tables.

Revision ID: 0002_web_research_and_live_mediakit
Revises: 0001_initial_schema
Create Date: 2026-12-15 04:45:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0002_web_research_and_live_mediakit"
down_revision: Union[str, Sequence[str], None] = "0001_initial_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


JSONB_TYPE = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    op.add_column(
        "advertisers",
        sa.Column(
            "discovery_source",
            sa.String(length=64),
            server_default="youtube_competitor",
            nullable=False,
        ),
    )
    op.add_column(
        "advertisers",
        sa.Column("research_evidence", sa.Text(), nullable=True),
    )
    op.create_index(
        "ix_advertisers_discovery_source",
        "advertisers",
        ["discovery_source"],
        unique=False,
    )

    op.create_table(
        "mediakit_access_tokens",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("token", sa.String(length=64), nullable=False),
        sa.Column("advertiser_id", sa.Integer(), nullable=True),
        sa.Column("label", sa.String(length=255), nullable=False),
        sa.Column("allowed_sections", JSONB_TYPE, nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("is_revoked", sa.Boolean(), nullable=False),
        sa.Column("view_count", sa.Integer(), nullable=False),
        sa.Column("first_viewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_viewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ai_questions_used", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["advertiser_id"], ["advertisers.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_mediakit_access_tokens_token",
        "mediakit_access_tokens",
        ["token"],
        unique=True,
    )
    op.create_index(
        "ix_mediakit_access_tokens_advertiser_id",
        "mediakit_access_tokens",
        ["advertiser_id"],
        unique=False,
    )
    op.create_index(
        "ix_mediakit_access_tokens_expires_at",
        "mediakit_access_tokens",
        ["expires_at"],
        unique=False,
    )

    op.create_table(
        "mediakit_view_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("token_id", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("ip_hash", sa.String(length=64), nullable=True),
        sa.Column("user_agent", sa.String(length=255), nullable=True),
        sa.Column("viewed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["token_id"], ["mediakit_access_tokens.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_mediakit_view_events_token_id",
        "mediakit_view_events",
        ["token_id"],
        unique=False,
    )
    op.create_index(
        "ix_mediakit_view_events_viewed_at",
        "mediakit_view_events",
        ["viewed_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_mediakit_view_events_viewed_at", table_name="mediakit_view_events")
    op.drop_index("ix_mediakit_view_events_token_id", table_name="mediakit_view_events")
    op.drop_table("mediakit_view_events")

    op.drop_index(
        "ix_mediakit_access_tokens_expires_at", table_name="mediakit_access_tokens"
    )
    op.drop_index(
        "ix_mediakit_access_tokens_advertiser_id", table_name="mediakit_access_tokens"
    )
    op.drop_index("ix_mediakit_access_tokens_token", table_name="mediakit_access_tokens")
    op.drop_table("mediakit_access_tokens")

    op.drop_index("ix_advertisers_discovery_source", table_name="advertisers")
    op.drop_column("advertisers", "research_evidence")
    op.drop_column("advertisers", "discovery_source")
