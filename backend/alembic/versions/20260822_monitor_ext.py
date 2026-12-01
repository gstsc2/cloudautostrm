"""监控整理扩展：本地目录源 / 清空源目录 / 洗版择优 / 后处理动作

- monitor_sources.source_type            account（默认）/ local
- monitor_organize_tasks.clean_empty_dirs 是否清空被搬空的源目录（默认 0）
- monitor_organize_tasks.dedupe_policy    洗版择优策略 off / keep_best（默认 off）
- monitor_organize_tasks.post_actions_json 后处理动作 JSON 数组字符串

Revision ID: 20260822_monitor_ext
Revises: 20260821_monitor_period_tag
Create Date: 2026-08-22 10:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

# revision identifiers, used by Alembic.
revision = "20260822_monitor_ext"
down_revision = "20260821_monitor_period_tag"
branch_labels = None
depends_on = None

_SOURCES_TABLE = "monitor_sources"
_TASKS_TABLE = "monitor_organize_tasks"

# (表, 列, 列定义)
_COLUMNS: tuple[tuple[str, str, sa.Column], ...] = (
    (
        _SOURCES_TABLE,
        "source_type",
        sa.Column("source_type", sa.String(length=16), nullable=False, server_default="account"),
    ),
    (
        _TASKS_TABLE,
        "clean_empty_dirs",
        sa.Column("clean_empty_dirs", sa.Boolean(), nullable=False, server_default="0"),
    ),
    (
        _TASKS_TABLE,
        "dedupe_policy",
        sa.Column("dedupe_policy", sa.String(length=16), nullable=False, server_default="off"),
    ),
    (
        _TASKS_TABLE,
        "post_actions_json",
        sa.Column("post_actions_json", sa.Text(), nullable=True),
    ),
)


def _has_column(bind, table: str, column: str) -> bool:
    inspector = inspect(bind)
    if table not in set(inspector.get_table_names()):
        return False
    return column in {item["name"] for item in inspector.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    # 幂等：列已在就跳过（便于本地反复 upgrade）
    for table, column, column_type in _COLUMNS:
        if _has_column(bind, table, column):
            continue
        op.add_column(table, column_type)


def downgrade() -> None:
    bind = op.get_bind()
    for table, column, _column_type in reversed(_COLUMNS):
        if not _has_column(bind, table, column):
            continue
        with op.batch_alter_table(table) as batch_op:
            batch_op.drop_column(column)
