"""v2.42.0: 为 strm_scrape_items 增加 source_fid 列与索引，支持改名后保留手动锁定与 TMDB 绑定。

Revision ID: 20260914_strm_scrape_source_fid
Revises: 20260913_drop_workflows_tables
Create Date: 2026-12-04 21:30:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20260914_strm_scrape_source_fid"
down_revision = "20260913_drop_workflows_tables"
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
    if not _table_exists(insp, "strm_scrape_items"):
        return
    if not _column_exists(insp, "strm_scrape_items", "source_fid"):
        op.add_column(
            "strm_scrape_items",
            sa.Column("source_fid", sa.String(length=128), nullable=True),
        )
    if not _index_exists(insp, "strm_scrape_items", "ix_strm_scrape_items_source_fid"):
        op.create_index(
            "ix_strm_scrape_items_source_fid",
            "strm_scrape_items",
            ["source_fid"],
            unique=False,
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not _table_exists(insp, "strm_scrape_items"):
        return
    if _index_exists(insp, "strm_scrape_items", "ix_strm_scrape_items_source_fid"):
        op.drop_index("ix_strm_scrape_items_source_fid", table_name="strm_scrape_items")
    if _column_exists(insp, "strm_scrape_items", "source_fid"):
        op.drop_column("strm_scrape_items", "source_fid")
