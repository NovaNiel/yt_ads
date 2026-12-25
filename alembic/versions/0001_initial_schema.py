"""Initial database schema for youtube-ads-agent.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-15 00:00:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0001_initial_schema"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


JSONB_TYPE = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    op.create_table(
        "channel_snapshots",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("subscribers", sa.BigInteger(), nullable=False),
        sa.Column("avg_views_10", sa.Integer(), nullable=False),
        sa.Column("demographics_json", JSONB_TYPE, nullable=False),
        sa.Column("top_videos_json", JSONB_TYPE, nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_channel_snapshots_created_at",
        "channel_snapshots",
        ["created_at"],
        unique=False,
    )

    op.create_table(
        "competitors",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("identifier", sa.String(length=255), nullable=False),
        sa.Column("resolved_channel_id", sa.String(length=64), nullable=True),
        sa.Column("uploads_playlist_id", sa.String(length=64), nullable=True),
        sa.Column("title", sa.String(length=255), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("last_scraped_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("identifier"),
    )

    op.create_table(
        "scraped_videos",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("video_id", sa.String(length=32), nullable=False),
        sa.Column("competitor_id", sa.Integer(), nullable=True),
        sa.Column("title", sa.String(length=500), nullable=False),
        sa.Column("url", sa.String(length=512), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("has_sponsor_signals", sa.Boolean(), nullable=False),
        sa.Column("scraped_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["competitor_id"], ["competitors.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_scraped_videos_video_id",
        "scraped_videos",
        ["video_id"],
        unique=True,
    )
    op.create_index(
        "ix_scraped_videos_competitor_id",
        "scraped_videos",
        ["competitor_id"],
        unique=False,
    )

    op.create_table(
        "advertisers",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("brand_name", sa.String(length=255), nullable=False),
        sa.Column("domain", sa.String(length=255), nullable=False),
        sa.Column("website_url", sa.String(length=1024), nullable=True),
        sa.Column("contact_email", sa.String(length=320), nullable=True),
        sa.Column("source_video_url", sa.String(length=512), nullable=True),
        sa.Column("integration_context", sa.Text(), nullable=True),
        sa.Column("relevance_score", sa.Integer(), nullable=True),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_advertisers_domain", "advertisers", ["domain"], unique=True)
    op.create_index("ix_advertisers_status", "advertisers", ["status"], unique=False)

    op.create_table(
        "outreach_emails",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("advertiser_id", sa.Integer(), nullable=False),
        sa.Column("step", sa.Integer(), nullable=False),
        sa.Column("subject", sa.String(length=500), nullable=False),
        sa.Column("body_html", sa.Text(), nullable=False),
        sa.Column("matched_video_url", sa.String(length=512), nullable=True),
        sa.Column("reasoning", sa.Text(), nullable=True),
        sa.Column("gmail_thread_id", sa.String(length=128), nullable=True),
        sa.Column("gmail_message_id", sa.String(length=128), nullable=True),
        sa.Column("rfc_message_id", sa.String(length=255), nullable=True),
        sa.Column("gmail_draft_id", sa.String(length=128), nullable=True),
        sa.Column("telegram_message_id", sa.BigInteger(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("scheduled_send_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_followup_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["advertiser_id"], ["advertisers.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_outreach_emails_advertiser_id",
        "outreach_emails",
        ["advertiser_id"],
        unique=False,
    )
    op.create_index(
        "ix_outreach_emails_gmail_thread_id",
        "outreach_emails",
        ["gmail_thread_id"],
        unique=False,
    )
    op.create_index(
        "ix_outreach_emails_status",
        "outreach_emails",
        ["status"],
        unique=False,
    )
    op.create_index(
        "ix_outreach_emails_scheduled_send_at",
        "outreach_emails",
        ["scheduled_send_at"],
        unique=False,
    )
    op.create_index(
        "ix_outreach_emails_next_followup_at",
        "outreach_emails",
        ["next_followup_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_outreach_emails_next_followup_at", table_name="outreach_emails")
    op.drop_index("ix_outreach_emails_scheduled_send_at", table_name="outreach_emails")
    op.drop_index("ix_outreach_emails_status", table_name="outreach_emails")
    op.drop_index("ix_outreach_emails_gmail_thread_id", table_name="outreach_emails")
    op.drop_index("ix_outreach_emails_advertiser_id", table_name="outreach_emails")
    op.drop_table("outreach_emails")

    op.drop_index("ix_advertisers_status", table_name="advertisers")
    op.drop_index("ix_advertisers_domain", table_name="advertisers")
    op.drop_table("advertisers")

    op.drop_index("ix_scraped_videos_competitor_id", table_name="scraped_videos")
    op.drop_index("ix_scraped_videos_video_id", table_name="scraped_videos")
    op.drop_table("scraped_videos")

    op.drop_table("competitors")

    op.drop_index("ix_channel_snapshots_created_at", table_name="channel_snapshots")
    op.drop_table("channel_snapshots")
