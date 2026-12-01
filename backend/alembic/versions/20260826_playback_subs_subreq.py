"""播放遥测 + 豆瓣/MoviePilot 订阅 + HDHive 账号 + 订阅请求通道

新增 7 张表：
- `playback_records`
- `douban_subscriptions` / `douban_subscription_items`
- `moviepilot_subscriptions`
- `hdhive_accounts`
- `subreq_requests` / `subreq_channel_states`

全部先判存在，upgrade / downgrade 幂等。

Revision ID: 20260826_playback_subs_subreq
Revises: 20260825_media_post_and_scrape
Create Date: 2026-11-27 11:12:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "20260826_playback_subs_subreq"
down_revision = "20260825_media_post_and_scrape"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    tables = set(inspect(bind).get_table_names())

    if "playback_records" not in tables:
        op.create_table(
            "playback_records",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("route", sa.String(length=128), nullable=False, server_default=""),
            sa.Column("proxy_mode", sa.String(length=32), nullable=False, server_default="302"),
            sa.Column("file_path", sa.Text(), nullable=True),
            sa.Column("media_title", sa.String(length=512), nullable=True),
            sa.Column("client_ip", sa.String(length=64), nullable=True),
            sa.Column("user_agent", sa.String(length=512), nullable=True),
            sa.Column("cache_hit", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("seed_source_drive", sa.String(length=64), nullable=True),
            sa.Column("seed_source_account", sa.String(length=128), nullable=True),
            sa.Column("status_code", sa.Integer(), nullable=False, server_default="302"),
            sa.Column("auth_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("rate_limit_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("resolve_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("output_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("stream_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("match_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("source_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("restore_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("link_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("total_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("error_stage", sa.String(length=64), nullable=True),
            sa.Column("error_reason", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_playback_records_route", "playback_records", ["route"])
        op.create_index("ix_playback_records_proxy_mode", "playback_records", ["proxy_mode"])
        op.create_index("ix_playback_records_cache_hit", "playback_records", ["cache_hit"])
        op.create_index("ix_playback_records_seed_source_drive", "playback_records", ["seed_source_drive"])
        op.create_index("ix_playback_records_error_stage", "playback_records", ["error_stage"])
        op.create_index("ix_playback_records_created_at", "playback_records", ["created_at"])

    if "douban_subscriptions" not in tables:
        op.create_table(
            "douban_subscriptions",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("main_category", sa.String(length=64), nullable=False),
            sa.Column("sub_category", sa.String(length=64), nullable=False),
            sa.Column("top_n", sa.Integer(), nullable=False, server_default="20"),
            sa.Column("min_rating", sa.Float(), nullable=False, server_default="0"),
            sa.Column("target_account_name", sa.String(length=128), nullable=True),
            sa.Column("savepath", sa.Text(), nullable=True),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default="1"),
            sa.Column("auto_create_task", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("consecutive_failures", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("workflow_ids_json", sa.Text(), nullable=True),
            sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id"),
        )

    if "douban_subscription_items" not in tables:
        op.create_table(
            "douban_subscription_items",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("subscription_id", sa.Integer(), nullable=False),
            sa.Column("douban_id", sa.String(length=64), nullable=False),
            sa.Column("title", sa.String(length=512), nullable=False),
            sa.Column("year", sa.Integer(), nullable=True),
            sa.Column("rating", sa.Float(), nullable=True),
            sa.Column("media_type", sa.String(length=16), nullable=True),
            sa.Column("tmdb_id", sa.Integer(), nullable=True),
            sa.Column("poster_url", sa.Text(), nullable=True),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="discovered"),
            sa.Column("linked_task_id", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["subscription_id"], ["douban_subscriptions.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("subscription_id", "douban_id", name="uq_douban_sub_items_sub_douban"),
        )
        op.create_index("ix_douban_subscription_items_subscription_id", "douban_subscription_items", ["subscription_id"])
        op.create_index("ix_douban_subscription_items_douban_id", "douban_subscription_items", ["douban_id"])
        op.create_index("ix_douban_subscription_items_tmdb_id", "douban_subscription_items", ["tmdb_id"])
        op.create_index("ix_douban_subscription_items_status", "douban_subscription_items", ["status"])

    if "moviepilot_subscriptions" not in tables:
        op.create_table(
            "moviepilot_subscriptions",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("mp_sub_id", sa.String(length=128), nullable=True),
            sa.Column("title", sa.String(length=512), nullable=False),
            sa.Column("media_type", sa.String(length=16), nullable=False, server_default="tv"),
            sa.Column("tmdb_id", sa.Integer(), nullable=True),
            sa.Column("year", sa.Integer(), nullable=True),
            sa.Column("season", sa.Integer(), nullable=True),
            sa.Column("quality_profile_id", sa.String(length=64), nullable=True),
            sa.Column("filter_json", sa.Text(), nullable=True),
            sa.Column("state", sa.String(length=32), nullable=False, server_default="active"),
            sa.Column("target_account_name", sa.String(length=128), nullable=True),
            sa.Column("savepath", sa.Text(), nullable=True),
            sa.Column("linked_task_id", sa.Integer(), nullable=True),
            sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_moviepilot_subscriptions_mp_sub_id", "moviepilot_subscriptions", ["mp_sub_id"])
        op.create_index("ix_moviepilot_subscriptions_tmdb_id", "moviepilot_subscriptions", ["tmdb_id"])
        op.create_index("ix_moviepilot_subscriptions_state", "moviepilot_subscriptions", ["state"])

    if "hdhive_accounts" not in tables:
        op.create_table(
            "hdhive_accounts",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("base_url", sa.String(length=512), nullable=False, server_default="https://hdhive.org"),
            sa.Column("client_id", sa.String(length=255), nullable=True),
            sa.Column("app_secret", sa.Text(), nullable=True),
            sa.Column("access_token", sa.Text(), nullable=True),
            sa.Column("refresh_token", sa.Text(), nullable=True),
            sa.Column("role", sa.String(length=32), nullable=False, server_default="member"),
            sa.Column("points", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("auto_unlock_max_points", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("checkin_enabled", sa.Boolean(), nullable=False, server_default="1"),
            sa.Column("checkin_is_gambler", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default="1"),
            sa.Column("last_checkin_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_checkin_result", sa.Text(), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id"),
        )

    if "subreq_requests" not in tables:
        op.create_table(
            "subreq_requests",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("channel", sa.String(length=64), nullable=False, server_default="web"),
            sa.Column("external_user_id", sa.String(length=128), nullable=True),
            sa.Column("external_username", sa.String(length=255), nullable=True),
            sa.Column("chat_id", sa.String(length=128), nullable=True),
            sa.Column("reply_token", sa.String(length=255), nullable=True),
            sa.Column("reply_token_expire_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("media_source", sa.String(length=32), nullable=False, server_default="tmdb"),
            sa.Column("media_type", sa.String(length=16), nullable=False, server_default="movie"),
            sa.Column("tmdb_id", sa.Integer(), nullable=True),
            sa.Column("title", sa.String(length=512), nullable=False),
            sa.Column("year", sa.Integer(), nullable=True),
            sa.Column("season", sa.Integer(), nullable=True),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
            sa.Column("auto_approved", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("requested_account", sa.String(length=128), nullable=True),
            sa.Column("workflow_ids_json", sa.Text(), nullable=True),
            sa.Column("decided_by_user_id", sa.Integer(), nullable=True),
            sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("reject_reason", sa.Text(), nullable=True),
            sa.Column("linked_task_id", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_subreq_requests_channel", "subreq_requests", ["channel"])
        op.create_index("ix_subreq_requests_external_user_id", "subreq_requests", ["external_user_id"])
        op.create_index("ix_subreq_requests_tmdb_id", "subreq_requests", ["tmdb_id"])
        op.create_index("ix_subreq_requests_status", "subreq_requests", ["status"])
        op.create_index("ix_subreq_requests_created_at", "subreq_requests", ["created_at"])

    if "subreq_channel_states" not in tables:
        op.create_table(
            "subreq_channel_states",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("channel", sa.String(length=64), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default="1"),
            sa.Column("auto_approve", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("default_account", sa.String(length=128), nullable=True),
            sa.Column("config_json", sa.Text(), nullable=True),
            sa.Column("last_active_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("channel", name="uq_subreq_channel_states_channel"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    tables = set(inspect(bind).get_table_names())
    for name in (
        "subreq_channel_states",
        "subreq_requests",
        "hdhive_accounts",
        "moviepilot_subscriptions",
        "douban_subscription_items",
        "douban_subscriptions",
        "playback_records",
    ):
        if name in tables:
            op.drop_table(name)
