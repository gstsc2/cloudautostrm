"""add keyword_subscriptions, rss_subscriptions, rss_items, and tmdb_subscriptions

Revision ID: 20260901_keyword_rss_tmdb_subs
Revises: 20260831_strm_sync_redundant_settle
Create Date: 2026-11-28 00:08:00.000000
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20260901_keyword_rss_tmdb_subs"
down_revision = "20260831_strm_sync_redundant_settle"
branch_labels = None
depends_on = None


def _table_exists(name: str) -> bool:
    bind = op.get_bind()
    return sa.inspect(bind).has_table(name)


def upgrade() -> None:
    if not _table_exists("keyword_subscriptions"):
        op.create_table(
            "keyword_subscriptions",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("enabled", sa.Boolean(), server_default="1", nullable=False),
            sa.Column("keywords_json", sa.Text(), nullable=True),
            sa.Column("match_mode", sa.String(length=16), server_default="any", nullable=False),
            sa.Column("exclude_json", sa.Text(), nullable=True),
            sa.Column("drive_types_json", sa.Text(), nullable=True),
            sa.Column("min_size_gb", sa.Float(), server_default="0", nullable=False),
            sa.Column("max_size_gb", sa.Float(), server_default="0", nullable=False),
            sa.Column("quality_json", sa.Text(), nullable=True),
            sa.Column("interval_minutes", sa.Integer(), server_default="120", nullable=False),
            sa.Column("top_n", sa.Integer(), server_default="5", nullable=False),
            sa.Column("auto_create_task", sa.Boolean(), server_default="0", nullable=False),
            sa.Column("task_defaults_json", sa.Text(), nullable=True),
            sa.Column("last_run_at", sa.DateTime(), nullable=True),
            sa.Column("last_success_at", sa.DateTime(), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("last_matches_json", sa.Text(), nullable=True),
            sa.Column("consecutive_failures", sa.Integer(), server_default="0", nullable=False),
            sa.Column("created_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )

    if not _table_exists("rss_subscriptions"):
        op.create_table(
            "rss_subscriptions",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("enabled", sa.Boolean(), server_default="1", nullable=False),
            sa.Column("feed_url", sa.String(length=512), nullable=False),
            sa.Column("include_regex", sa.String(length=512), nullable=True),
            sa.Column("exclude_regex", sa.String(length=512), nullable=True),
            sa.Column("title_template", sa.String(length=512), nullable=True),
            sa.Column("interval_minutes", sa.Integer(), server_default="60", nullable=False),
            sa.Column("auto_create_task", sa.Boolean(), server_default="0", nullable=False),
            sa.Column("task_defaults_json", sa.Text(), nullable=True),
            sa.Column("last_fetched_at", sa.DateTime(), nullable=True),
            sa.Column("etag", sa.String(length=255), nullable=True),
            sa.Column("last_modified", sa.String(length=255), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("consecutive_failures", sa.Integer(), server_default="0", nullable=False),
            sa.Column("created_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )

    if not _table_exists("rss_items"):
        op.create_table(
            "rss_items",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("subscription_id", sa.Integer(), nullable=False),
            sa.Column("guid", sa.String(length=255), nullable=False),
            sa.Column("title", sa.String(length=512), nullable=False),
            sa.Column("link", sa.String(length=512), nullable=True),
            sa.Column("published_at", sa.String(length=64), nullable=True),
            sa.Column("matched_tmdb_id", sa.Integer(), nullable=True),
            sa.Column("task_id", sa.Integer(), nullable=True),
            sa.Column("status", sa.String(length=32), server_default="discovered", nullable=False),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.ForeignKeyConstraint(["subscription_id"], ["rss_subscriptions.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("subscription_id", "guid", name="uq_rss_item_sub_guid"),
        )
        op.create_index("ix_rss_items_subscription_id", "rss_items", ["subscription_id"], unique=False)

    if not _table_exists("tmdb_subscriptions"):
        op.create_table(
            "tmdb_subscriptions",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("enabled", sa.Boolean(), server_default="1", nullable=False),
            sa.Column("kind", sa.String(length=32), server_default="discover", nullable=False),
            sa.Column("media_type", sa.String(length=16), server_default="tv", nullable=False),
            sa.Column("params_json", sa.Text(), nullable=True),
            sa.Column("sort_by", sa.String(length=64), nullable=True),
            sa.Column("min_vote", sa.Float(), server_default="0", nullable=False),
            sa.Column("min_vote_count", sa.Integer(), server_default="0", nullable=False),
            sa.Column("year_from", sa.Integer(), nullable=True),
            sa.Column("year_to", sa.Integer(), nullable=True),
            sa.Column("top_n", sa.Integer(), server_default="10", nullable=False),
            sa.Column("interval_minutes", sa.Integer(), server_default="360", nullable=False),
            sa.Column("auto_create_task", sa.Boolean(), server_default="0", nullable=False),
            sa.Column("task_defaults_json", sa.Text(), nullable=True),
            sa.Column("last_synced_at", sa.DateTime(), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("last_items_json", sa.Text(), nullable=True),
            sa.Column("consecutive_failures", sa.Integer(), server_default="0", nullable=False),
            sa.Column("created_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )


def downgrade() -> None:
    if _table_exists("tmdb_subscriptions"):
        op.drop_table("tmdb_subscriptions")
    if _table_exists("rss_items"):
        op.drop_index("ix_rss_items_subscription_id", table_name="rss_items")
        op.drop_table("rss_items")
    if _table_exists("rss_subscriptions"):
        op.drop_table("rss_subscriptions")
    if _table_exists("keyword_subscriptions"):
        op.drop_table("keyword_subscriptions")
