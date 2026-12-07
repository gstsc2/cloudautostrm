"""v2.52.0: 为 drive_account_probe_scheduler_settings 增加 sign_in_enabled 列（网盘自动签到可选项，默认不勾选）。

Revision ID: 20261207_drive_probe_signin_opt
Revises: 20261207_edge_gateway_v11
Create Date: 2026-12-07 07:30:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20261207_drive_probe_signin_opt"
down_revision = "20261207_edge_gateway_v11"
branch_labels = None
depends_on = None

_TABLE_NAME = "drive_account_probe_scheduler_settings"
_COL_NAME = "sign_in_enabled"


def _table_exists(insp: sa.Inspector, table_name: str) -> bool:
    return table_name in set(insp.get_table_names())


def _column_exists(insp: sa.Inspector, table_name: str, column_name: str) -> bool:
    if not _table_exists(insp, table_name):
        return False
    return any(col.get("name") == column_name for col in insp.get_columns(table_name))


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not _table_exists(insp, _TABLE_NAME):
        return
    if not _column_exists(insp, _TABLE_NAME, _COL_NAME):
        op.add_column(
            _TABLE_NAME,
            sa.Column(_COL_NAME, sa.Boolean(), nullable=False, server_default="0"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not _table_exists(insp, _TABLE_NAME):
        return
    if not _column_exists(insp, _TABLE_NAME, _COL_NAME):
        return
    with op.batch_alter_table(_TABLE_NAME) as batch_op:
        batch_op.drop_column(_COL_NAME)
