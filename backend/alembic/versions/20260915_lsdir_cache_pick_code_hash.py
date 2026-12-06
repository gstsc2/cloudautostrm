"""v2.46.1: 为 drive_account_lsdir_cache 增加 pick_code、content_hash 列及 (account_id, fid) 复合索引。

115 网盘扫盘阶段即可持久化 pick_code 与 sha1，302 起播免额外 /files/get_info 反查，
大库目录更新与改名迁移查询提速且兼容 SQLite / MySQL 8.0 双库。

Revision ID: 20260915_lsdir_cache_pick_code_hash
Revises: 20260914_strm_scrape_source_fid
Create Date: 2026-12-06 10:20:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20260915_lsdir_cache_pick_code_hash"
down_revision = "20260914_strm_scrape_source_fid"
branch_labels = None
depends_on = None


def _table_exists(insp: sa.Inspector, table_name: str) -> bool:
    return table_name in set(insp.get_table_names())


def _column_exists(insp: sa.Inspector, table_name: str, col_name: str) -> bool:
    return any(c["name"] == col_name for c in insp.get_columns(table_name))


def _index_exists(insp: sa.Inspector, table_name: str, index_name: str) -> bool:
    return any(idx.get("name") == index_name for idx in insp.get_indexes(table_name))


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not _table_exists(insp, "drive_account_lsdir_cache"):
        return
    if not _column_exists(insp, "drive_account_lsdir_cache", "pick_code"):
        op.add_column(
            "drive_account_lsdir_cache",
            sa.Column("pick_code", sa.String(length=128), nullable=True),
        )
    if not _column_exists(insp, "drive_account_lsdir_cache", "content_hash"):
        op.add_column(
            "drive_account_lsdir_cache",
            sa.Column("content_hash", sa.String(length=128), nullable=True),
        )
    if not _index_exists(insp, "drive_account_lsdir_cache", "ix_drive_account_lsdir_cache_account_fid"):
        op.create_index(
            "ix_drive_account_lsdir_cache_account_fid",
            "drive_account_lsdir_cache",
            ["account_id", "fid"],
            unique=False,
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not _table_exists(insp, "drive_account_lsdir_cache"):
        return
    if _index_exists(insp, "drive_account_lsdir_cache", "ix_drive_account_lsdir_cache_account_fid"):
        op.drop_index("ix_drive_account_lsdir_cache_account_fid", table_name="drive_account_lsdir_cache")
    if _column_exists(insp, "drive_account_lsdir_cache", "content_hash"):
        op.drop_column("drive_account_lsdir_cache", "content_hash")
    if _column_exists(insp, "drive_account_lsdir_cache", "pick_code"):
        op.drop_column("drive_account_lsdir_cache", "pick_code")
