"""F-149: 监控整理任务新增「综艺集号策略」任务级覆盖列（SQLite / MySQL 8.0 双库幂等）。

Revision ID: 20260910_task_variety_mode
Revises: 20260909_soft_delete_items
Create Date: 2026-11-30 01:50:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20260910_task_variety_mode"
down_revision = "20260909_soft_delete_items"
branch_labels = None
depends_on = None

_TABLE = "monitor_organize_tasks"
_COLUMN = "variety_episode_mode"


def _column_exists(table: str, column: str) -> bool:
    insp = inspect(op.get_bind())
    if not insp.has_table(table):
        return False
    return any(col.get("name") == column for col in insp.get_columns(table))


def upgrade() -> None:
    if _column_exists(_TABLE, _COLUMN):
        return
    with op.batch_alter_table(_TABLE) as batch:
        batch.add_column(sa.Column(_COLUMN, sa.String(length=16), nullable=True))


def downgrade() -> None:
    if not _column_exists(_TABLE, _COLUMN):
        return
    with op.batch_alter_table(_TABLE) as batch:
        batch.drop_column(_COLUMN)
