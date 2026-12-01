"""整理后处理链：自建外部媒体库目标 + 刷新留痕

新增 2 张表：
- `external_media_targets`：外部媒体库目标（Emby / Plex / 飞牛影视）
- `media_refresh_logs`：每次「测试连接 / 刷新」的留痕（trigger = manual / post_process）

全部先判存在，upgrade / downgrade 都可重复执行（幂等）。

Revision ID: 20260823_media_post
Revises: 20260822_monitor_ext
Create Date: 2026-07-08 00:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "20260823_media_post"
down_revision = "20260822_monitor_ext"
branch_labels = None
depends_on = None

_TARGETS = "external_media_targets"
_LOGS = "media_refresh_logs"


def _index_exists(inspector, table_name: str, index_name: str) -> bool:
    try:
        return index_name in {idx["name"] for idx in inspector.get_indexes(table_name)}
    except Exception:
        return False


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    existing_tables = set(inspector.get_table_names())

    # 1. 外部媒体库目标
    if _TARGETS not in existing_tables:
        op.create_table(
            _TARGETS,
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("kind", sa.String(length=16), nullable=False),
            sa.Column("url", sa.Text(), nullable=False),
            sa.Column("token", sa.Text(), nullable=True),
            sa.Column("library_id_or_path", sa.Text(), nullable=True),
            sa.Column("path_prefix", sa.Text(), nullable=True),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default="1"),
            sa.Column("last_test_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_test_ok", sa.Boolean(), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_external_media_targets_kind", _TARGETS, ["kind"], unique=False)
    else:
        inspector = inspect(bind)
        if not _index_exists(inspector, _TARGETS, "ix_external_media_targets_kind"):
            op.create_index("ix_external_media_targets_kind", _TARGETS, ["kind"], unique=False)

    # 2. 刷新/测试留痕
    if _LOGS not in existing_tables:
        op.create_table(
            _LOGS,
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("target_id", sa.Integer(), nullable=False),
            sa.Column("kind", sa.String(length=16), nullable=False, server_default=""),
            sa.Column("trigger", sa.String(length=16), nullable=False, server_default="manual"),
            sa.Column("success", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("message", sa.Text(), nullable=True),
            sa.Column("detail_json", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["target_id"], [f"{_TARGETS}.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_media_refresh_logs_target_id", _LOGS, ["target_id"], unique=False)
        op.create_index("ix_media_refresh_logs_trigger", _LOGS, ["trigger"], unique=False)
        op.create_index("ix_media_refresh_logs_created_at", _LOGS, ["created_at"], unique=False)
    else:
        inspector = inspect(bind)
        for index_name, columns in (
            ("ix_media_refresh_logs_target_id", ["target_id"]),
            ("ix_media_refresh_logs_trigger", ["trigger"]),
            ("ix_media_refresh_logs_created_at", ["created_at"]),
        ):
            if not _index_exists(inspector, _LOGS, index_name):
                op.create_index(index_name, _LOGS, columns, unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    existing_tables = set(inspector.get_table_names())

    # 反序删表：先删有外键的子表
    if _LOGS in existing_tables:
        op.drop_table(_LOGS)
    if _TARGETS in existing_tables:
        op.drop_table(_TARGETS)
