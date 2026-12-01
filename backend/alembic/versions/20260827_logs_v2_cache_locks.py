"""执行日志拆表 v2 + TMDB 搜索缓存 + 跨进程网盘令牌锁

新增 5 张表：
- `task_execution_files`
- `task_execution_log_entries`
- `sync_execution_log_entries`
- `tmdb_search_cache`
- `drive_account_token_locks`

Revision ID: 20260827_logs_v2_cache_locks
Revises: 20260826_playback_subs_subreq
Create Date: 2026-11-27 11:18:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "20260827_logs_v2_cache_locks"
down_revision = "20260826_playback_subs_subreq"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    tables = set(inspect(bind).get_table_names())

    if "task_execution_files" not in tables:
        op.create_table(
            "task_execution_files",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("execution_id", sa.Integer(), nullable=False),
            sa.Column("task_id", sa.Integer(), nullable=False),
            sa.Column("origin_name", sa.String(length=512), nullable=False),
            sa.Column("target_name", sa.String(length=512), nullable=True),
            sa.Column("saved_fid", sa.String(length=128), nullable=True),
            sa.Column("relative_dir", sa.String(length=1024), nullable=True),
            sa.Column("file_size", sa.BigInteger(), nullable=False, server_default="0"),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="transferred"),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["execution_id"], ["task_executions.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_task_execution_files_execution_id", "task_execution_files", ["execution_id"])
        op.create_index("ix_task_execution_files_task_id", "task_execution_files", ["task_id"])
        op.create_index("ix_task_execution_files_saved_fid", "task_execution_files", ["saved_fid"])
        op.create_index("ix_task_execution_files_status", "task_execution_files", ["status"])

    if "task_execution_log_entries" not in tables:
        op.create_table(
            "task_execution_log_entries",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("execution_id", sa.Integer(), nullable=False),
            sa.Column("seq", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("ts", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("kind", sa.String(length=32), nullable=False, server_default="log"),
            sa.Column("level", sa.String(length=16), nullable=False, server_default="INFO"),
            sa.Column("stage", sa.String(length=64), nullable=True),
            sa.Column("message", sa.Text(), nullable=False),
            sa.Column("data_json", sa.Text(), nullable=True),
            sa.ForeignKeyConstraint(["execution_id"], ["task_executions.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_task_execution_log_entries_execution_id", "task_execution_log_entries", ["execution_id"])
        op.create_index("ix_task_execution_log_entries_level", "task_execution_log_entries", ["level"])
        op.create_index("ix_task_execution_log_entries_stage", "task_execution_log_entries", ["stage"])

    if "sync_execution_log_entries" not in tables:
        op.create_table(
            "sync_execution_log_entries",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("sync_execution_id", sa.Integer(), nullable=False),
            sa.Column("seq", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("ts", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("kind", sa.String(length=32), nullable=False, server_default="log"),
            sa.Column("level", sa.String(length=16), nullable=False, server_default="INFO"),
            sa.Column("stage", sa.String(length=64), nullable=True),
            sa.Column("message", sa.Text(), nullable=False),
            sa.Column("data_json", sa.Text(), nullable=True),
            sa.ForeignKeyConstraint(["sync_execution_id"], ["sync_executions.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_sync_execution_log_entries_sync_execution_id", "sync_execution_log_entries", ["sync_execution_id"])
        op.create_index("ix_sync_execution_log_entries_level", "sync_execution_log_entries", ["level"])
        op.create_index("ix_sync_execution_log_entries_stage", "sync_execution_log_entries", ["stage"])

    if "tmdb_search_cache" not in tables:
        op.create_table(
            "tmdb_search_cache",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("language", sa.String(length=16), nullable=False, server_default="zh-CN"),
            sa.Column("media_type", sa.String(length=16), nullable=False, server_default="multi"),
            sa.Column("query", sa.String(length=255), nullable=False),
            sa.Column("year", sa.String(length=16), nullable=False, server_default=""),
            sa.Column("results_json", sa.Text(), nullable=False),
            sa.Column("hit_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("language", "media_type", "query", "year", name="uq_tmdb_search_cache_key"),
        )
        op.create_index("ix_tmdb_search_cache_query", "tmdb_search_cache", ["query"])
        op.create_index("ix_tmdb_search_cache_expires_at", "tmdb_search_cache", ["expires_at"])

    if "drive_account_token_locks" not in tables:
        op.create_table(
            "drive_account_token_locks",
            sa.Column("account_id", sa.Integer(), nullable=False),
            sa.Column("owner", sa.String(length=128), nullable=False),
            sa.Column("refresh_token", sa.Text(), nullable=True),
            sa.Column("locked_at_epoch", sa.Float(), nullable=False, server_default="0"),
            sa.Column("expires_at_epoch", sa.Float(), nullable=False, server_default="0"),
            sa.ForeignKeyConstraint(["account_id"], ["drive_accounts.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("account_id"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    tables = set(inspect(bind).get_table_names())
    for name in (
        "drive_account_token_locks",
        "tmdb_search_cache",
        "sync_execution_log_entries",
        "task_execution_log_entries",
        "task_execution_files",
    ):
        if name in tables:
            op.drop_table(name)
