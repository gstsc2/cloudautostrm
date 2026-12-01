"""add priority column to drive_accounts (F-066)

Revision ID: 20260902_drive_account_priority
Revises: 20260901_keyword_rss_tmdb_subs
Create Date: 2026-11-28 01:56:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20260902_drive_account_priority"
down_revision = "20260901_keyword_rss_tmdb_subs"
branch_labels = None
depends_on = None


def _has_column(table_name: str, column_name: str) -> bool:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not insp.has_table(table_name):
        return False
    return any(col.get("name") == column_name for col in insp.get_columns(table_name))


def upgrade() -> None:
    if not _has_column("drive_accounts", "priority"):
        op.add_column(
            "drive_accounts",
            sa.Column("priority", sa.Integer(), nullable=False, server_default="100"),
        )


def downgrade() -> None:
    if _has_column("drive_accounts", "priority"):
        with op.batch_alter_table("drive_accounts") as batch_op:
            batch_op.drop_column("priority")
