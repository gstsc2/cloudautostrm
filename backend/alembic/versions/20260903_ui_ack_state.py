"""create ui_ack_state table (F-074)

Revision ID: 20260903_ui_ack_state
Revises: 20260902_drive_account_priority
Create Date: 2026-11-28 05:25:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20260903_ui_ack_state"
down_revision = "20260902_drive_account_priority"
branch_labels = None
depends_on = None


def _has_table(table_name: str) -> bool:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    return bool(insp.has_table(table_name))


def upgrade() -> None:
    if not _has_table("ui_ack_state"):
        op.create_table(
            "ui_ack_state",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("key", sa.String(length=64), nullable=False, unique=True),
            sa.Column("until_id", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("until_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )


def downgrade() -> None:
    if _has_table("ui_ack_state"):
        op.drop_table("ui_ack_state")
