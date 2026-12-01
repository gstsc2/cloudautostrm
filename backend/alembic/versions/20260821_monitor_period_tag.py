"""监控整理：整理任务增加 period_tag 开关

Revision ID: 20260821_monitor_period_tag
Revises: 20260820_monitor_organize
Create Date: 2026-07-07 02:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

# revision identifiers, used by Alembic.
revision = "20260821_monitor_period_tag"
down_revision = "20260820_monitor_organize"
branch_labels = None
depends_on = None

_TABLE = "monitor_organize_tasks"
_COLUMN = "period_tag"


def _has_column(bind, column: str) -> bool:
    inspector = inspect(bind)
    if _TABLE not in set(inspector.get_table_names()):
        return False
    return column in {item["name"] for item in inspector.get_columns(_TABLE)}


def upgrade() -> None:
    bind = op.get_bind()
    # 幂等：列已在就跳过（便于本地反复 upgrade）
    if _has_column(bind, _COLUMN):
        return
    op.add_column(
        _TABLE,
        sa.Column(_COLUMN, sa.Boolean(), nullable=False, server_default="1"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if not _has_column(bind, _COLUMN):
        return
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.drop_column(_COLUMN)
