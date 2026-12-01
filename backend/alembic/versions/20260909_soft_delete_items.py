"""R2-152: 新增 soft_delete_items 软删除台账表（SQLite / MySQL 8.0 双库幂等）。

Revision ID: 20260909_soft_delete_items
Revises: 20260908_identify_cache
Create Date: 2026-11-30 00:05:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20260909_soft_delete_items"
down_revision = "20260908_identify_cache"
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
    if not _table_exists("soft_delete_items"):
        op.create_table(
            "soft_delete_items",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("account_id", sa.Integer(), nullable=False),
            sa.Column("account_name", sa.String(length=128), nullable=False, server_default=""),
            sa.Column("drive_type", sa.String(length=32), nullable=False, server_default=""),
            sa.Column("src_path", sa.String(length=512), nullable=False, server_default=""),
            sa.Column("dst_path", sa.String(length=512), nullable=False, server_default=""),
            sa.Column("fid", sa.String(length=128), nullable=False, server_default=""),
            sa.Column("size", sa.BigInteger(), nullable=False, server_default="0"),
            sa.Column("is_dir", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column(
                "deleted_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.Column("deleted_by", sa.String(length=128), nullable=False, server_default=""),
            sa.Column("reason", sa.String(length=255), nullable=True),
            sa.Column("restored_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("purged_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("purge_after", sa.DateTime(timezone=True), nullable=False),
        )
    if not _index_exists("soft_delete_items", "ix_soft_delete_account_purged"):
        op.create_index("ix_soft_delete_account_purged", "soft_delete_items", ["account_id", "purged_at"])
    if not _index_exists("soft_delete_items", "ix_soft_delete_drive_purge_after"):
        op.create_index("ix_soft_delete_drive_purge_after", "soft_delete_items", ["drive_type", "purge_after"])


def downgrade() -> None:
    if _table_exists("soft_delete_items"):
        if _index_exists("soft_delete_items", "ix_soft_delete_drive_purge_after"):
            op.drop_index("ix_soft_delete_drive_purge_after", table_name="soft_delete_items")
        if _index_exists("soft_delete_items", "ix_soft_delete_account_purged"):
            op.drop_index("ix_soft_delete_account_purged", table_name="soft_delete_items")
        op.drop_table("soft_delete_items")
