"""F-046: 新增 identify_cache 识别缓存表（SQLite / MySQL 8.0 双库幂等）。

Revision ID: 20260908_identify_cache
Revises: 20260907_push_subscriptions
Create Date: 2026-11-29 22:00:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20260908_identify_cache"
down_revision = "20260907_push_subscriptions"
branch_labels = None
depends_on = None


def _table_exists(name: str) -> bool:
    return inspect(op.get_bind()).has_table(name)


def _index_exists(table: str, index_name: str) -> bool:
    insp = inspect(op.get_bind())
    if not insp.has_table(table):
        return False
    return any(idx.get("name") == index_name for idx in insp.get_indexes(table))


def upgrade() -> None:
    if not _table_exists("identify_cache"):
        op.create_table(
            "identify_cache",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("cache_key", sa.String(length=64), nullable=False),
            sa.Column("media_type", sa.String(length=16), nullable=False, server_default=""),
            sa.Column("title", sa.String(length=255), nullable=False, server_default=""),
            sa.Column("year", sa.Integer(), nullable=True),
            sa.Column("tmdb_id", sa.String(length=64), nullable=True),
            sa.Column("season", sa.Integer(), nullable=True),
            sa.Column("stage", sa.String(length=32), nullable=False, server_default="tmdb"),
            sa.Column("confidence", sa.Float(), nullable=False, server_default="0"),
            sa.Column("payload_json", sa.Text(), nullable=True),
            sa.Column("hits", sa.Integer(), nullable=False, server_default="0"),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.UniqueConstraint("cache_key", name="uq_identify_cache_key"),
        )
    if not _index_exists("identify_cache", "ix_identify_cache_updated_at"):
        op.create_index("ix_identify_cache_updated_at", "identify_cache", ["updated_at"])


def downgrade() -> None:
    if _table_exists("identify_cache"):
        if _index_exists("identify_cache", "ix_identify_cache_updated_at"):
            op.drop_index("ix_identify_cache_updated_at", table_name="identify_cache")
        op.drop_table("identify_cache")
