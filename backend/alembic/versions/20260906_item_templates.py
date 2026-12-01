"""F-069: 新增 item_templates 任务套装模板表（单一迁移 head，SQLite / MySQL 8.0 双库兼容）。

Revision ID: 20260906_item_templates
Revises: 20260905_audit_actor_orphan
Create Date: 2026-11-28 17:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20260906_item_templates"
down_revision = "20260905_audit_actor_orphan"
branch_labels = None
depends_on = None


def _table_exists(name: str) -> bool:
    bind = op.get_bind()
    return sa.inspect(bind).has_table(name)


def upgrade() -> None:
    if not _table_exists("item_templates"):
        op.create_table(
            "item_templates",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column("uid", sa.String(length=64), nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("payload_json", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("uid", name="uq_item_templates_uid"),
        )


def downgrade() -> None:
    if _table_exists("item_templates"):
        op.drop_table("item_templates")
