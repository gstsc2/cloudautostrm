"""T9: 新增 push_subscriptions 浏览器 Web Push 订阅表（单一迁移 head，SQLite / MySQL 8.0 双库兼容）。

Revision ID: 20260907_push_subscriptions
Revises: 20260906_item_templates
Create Date: 2026-11-28 23:15:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20260907_push_subscriptions"
down_revision = "20260906_item_templates"
branch_labels = None
depends_on = None


def _table_exists(name: str) -> bool:
    bind = op.get_bind()
    return sa.inspect(bind).has_table(name)


def upgrade() -> None:
    if not _table_exists("push_subscriptions"):
        op.create_table(
            "push_subscriptions",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column("endpoint", sa.String(length=512), nullable=False),
            sa.Column("p256dh", sa.String(length=255), nullable=False),
            sa.Column("auth", sa.String(length=128), nullable=False),
            sa.Column("ua", sa.String(length=512), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("last_ok_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("fail_count", sa.Integer(), server_default="0", nullable=False),
            sa.Column("enabled", sa.Boolean(), server_default="1", nullable=False),
            sa.UniqueConstraint("endpoint", name="uq_push_subscriptions_endpoint"),
        )
        op.create_index("ix_push_subscriptions_enabled", "push_subscriptions", ["enabled"], unique=False)


def downgrade() -> None:
    if _table_exists("push_subscriptions"):
        op.drop_index("ix_push_subscriptions_enabled", table_name="push_subscriptions")
        op.drop_table("push_subscriptions")
