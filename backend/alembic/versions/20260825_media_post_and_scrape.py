"""后处理协议补全（飞牛完整凭据）+ 独立 STRM 刮削索引表

变更清单：
1. `external_media_targets` 新增 `username`、`password`、`secret`、`api_key`、`extra_config_json`
2. 新表 `strm_scrape_items`（独立 STRM 刮削索引）

Revision ID: 20260825_media_post_and_scrape
Revises: 20260824_organize_loop
Create Date: 2026-11-27 11:05:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "20260825_media_post_and_scrape"
down_revision = "20260824_organize_loop"
branch_labels = None
depends_on = None

_TARGETS = "external_media_targets"
_SCRAPE = "strm_scrape_items"


def _columns(inspector, table_name: str) -> set[str]:
    try:
        return {col["name"] for col in inspector.get_columns(table_name)}
    except Exception:
        return set()


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())

    if _TARGETS in tables:
        cols = _columns(inspector, _TARGETS)
        for col_name, col_type in (
            ("username", sa.String(length=255)),
            ("password", sa.Text()),
            ("secret", sa.Text()),
            ("api_key", sa.Text()),
            ("extra_config_json", sa.Text()),
        ):
            if col_name not in cols:
                op.add_column(_TARGETS, sa.Column(col_name, col_type, nullable=True))

    if _SCRAPE not in tables:
        op.create_table(
            _SCRAPE,
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("rel_path", sa.String(length=512), nullable=False),
            sa.Column("file_name", sa.String(length=512), nullable=False),
            sa.Column("dir_rel", sa.String(length=512), nullable=False, server_default=""),
            sa.Column("media_type", sa.String(length=16), nullable=True),
            sa.Column("title", sa.String(length=512), nullable=True),
            sa.Column("year", sa.Integer(), nullable=True),
            sa.Column("season", sa.Integer(), nullable=True),
            sa.Column("episode", sa.Integer(), nullable=True),
            sa.Column("tmdb_id", sa.Integer(), nullable=True),
            sa.Column("poster_path", sa.String(length=512), nullable=True),
            sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
            sa.Column("locked", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("has_nfo", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("has_poster", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("error", sa.Text(), nullable=True),
            sa.Column("metadata_json", sa.Text(), nullable=True),
            sa.Column("scraped_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("rel_path", name="uq_strm_scrape_items_rel_path"),
        )
        op.create_index("ix_strm_scrape_items_dir_rel", _SCRAPE, ["dir_rel"], unique=False)
        op.create_index("ix_strm_scrape_items_media_type", _SCRAPE, ["media_type"], unique=False)
        op.create_index("ix_strm_scrape_items_tmdb_id", _SCRAPE, ["tmdb_id"], unique=False)
        op.create_index("ix_strm_scrape_items_status", _SCRAPE, ["status"], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())

    if _SCRAPE in tables:
        op.drop_table(_SCRAPE)

    if _TARGETS in tables:
        cols = _columns(inspector, _TARGETS)
        with op.batch_alter_table(_TARGETS) as batch_op:
            for col_name in ("extra_config_json", "api_key", "secret", "password", "username"):
                if col_name in cols:
                    batch_op.drop_column(col_name)
