"""v2.29.0 AI 智能体持久化表（agent_sessions / agent_messages / agent_action_approvals，SQLite / MySQL 8.0 双库幂等）。

Revision ID: 20260911_ai_agent
Revises: 20260910_task_variety_mode
Create Date: 2026-12-01 01:05:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20260911_ai_agent"
down_revision = "20260910_task_variety_mode"
branch_labels = None
depends_on = None


def _has_table(name: str) -> bool:
    return inspect(op.get_bind()).has_table(name)


def _has_index(table: str, index_name: str) -> bool:
    insp = inspect(op.get_bind())
    if not insp.has_table(table):
        return False
    return any(idx.get("name") == index_name for idx in insp.get_indexes(table))


def upgrade() -> None:
    if not _has_table("agent_sessions"):
        op.create_table(
            "agent_sessions",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("title", sa.String(length=200), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
    for idx_name, cols in (
        ("ix_agent_sessions_user_id", ["user_id"]),
        ("ix_agent_sessions_created_at", ["created_at"]),
        ("ix_agent_sessions_updated_at", ["updated_at"]),
    ):
        if not _has_index("agent_sessions", idx_name):
            op.create_index(idx_name, "agent_sessions", cols, unique=False)

    if not _has_table("agent_messages"):
        op.create_table(
            "agent_messages",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("session_id", sa.Integer(), nullable=False),
            sa.Column("role", sa.String(length=24), nullable=False),
            sa.Column("content", sa.Text(), nullable=True),
            sa.Column("tool_calls_json", sa.Text(), nullable=True),
            sa.Column("tool_name", sa.String(length=128), nullable=True),
            sa.Column("tool_call_id", sa.String(length=128), nullable=True),
            sa.Column("meta_json", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
    for idx_name, cols in (
        ("ix_agent_messages_session_id", ["session_id"]),
        ("ix_agent_messages_created_at", ["created_at"]),
    ):
        if not _has_index("agent_messages", idx_name):
            op.create_index(idx_name, "agent_messages", cols, unique=False)

    if not _has_table("agent_action_approvals"):
        op.create_table(
            "agent_action_approvals",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("session_id", sa.Integer(), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("tool_call_id", sa.String(length=128), nullable=False),
            sa.Column("tool_name", sa.String(length=128), nullable=False),
            sa.Column("risk_level", sa.String(length=16), nullable=False),
            sa.Column("title", sa.String(length=255), nullable=False),
            sa.Column("summary", sa.Text(), nullable=True),
            sa.Column("arguments_json", sa.Text(), nullable=True),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("result_json", sa.Text(), nullable=True),
            sa.Column("decided_by", sa.Integer(), nullable=True),
            sa.Column("decided_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
    for idx_name, cols in (
        ("ix_agent_action_approvals_session_id", ["session_id"]),
        ("ix_agent_action_approvals_user_id", ["user_id"]),
        ("ix_agent_action_approvals_tool_name", ["tool_name"]),
        ("ix_agent_action_approvals_status", ["status"]),
        ("ix_agent_action_approvals_created_at", ["created_at"]),
    ):
        if not _has_index("agent_action_approvals", idx_name):
            op.create_index(idx_name, "agent_action_approvals", cols, unique=False)


def downgrade() -> None:
    for table in ("agent_action_approvals", "agent_messages", "agent_sessions"):
        if _has_table(table):
            op.drop_table(table)
