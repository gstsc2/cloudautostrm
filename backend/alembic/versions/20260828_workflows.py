"""工作流编排引擎：`workflows`、`workflow_runs`、`workflow_run_steps`。

全部先判存在，兼容 SQLite 与 MySQL（无 TEXT server_default、无超长索引、无重复唯一索引）。

Revision ID: 20260828_workflows
Revises: 20260827_logs_v2_cache_locks
Create Date: 2026-11-27 11:46:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "20260828_workflows"
down_revision = "20260827_logs_v2_cache_locks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    tables = set(inspect(bind).get_table_names())

    if "workflows" not in tables:
        op.create_table(
            "workflows",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("uid", sa.String(length=36), nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default="1"),
            sa.Column("trigger_type", sa.String(length=32), nullable=False, server_default="manual"),
            sa.Column("crontab", sa.String(length=64), nullable=True),
            sa.Column("timezone", sa.String(length=64), nullable=False, server_default="Asia/Shanghai"),
            sa.Column("hook_task_uids_json", sa.Text(), nullable=True),
            sa.Column("hook_require_new_files", sa.Boolean(), nullable=False, server_default="1"),
            sa.Column("on_failure", sa.String(length=16), nullable=False, server_default="stop"),
            sa.Column("steps_json", sa.Text(), nullable=False),
            sa.Column("webhook_token", sa.String(length=128), nullable=True),
            sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_status", sa.String(length=16), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("uid", name="uq_workflows_uid"),
        )
        op.create_index("ix_workflows_trigger_type", "workflows", ["trigger_type"])

    if "workflow_runs" not in tables:
        op.create_table(
            "workflow_runs",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("run_uid", sa.String(length=36), nullable=False),
            sa.Column("workflow_id", sa.Integer(), nullable=False),
            sa.Column("trigger_source", sa.String(length=64), nullable=False, server_default="manual"),
            sa.Column("status", sa.String(length=16), nullable=False, server_default="running"),
            sa.Column("summary", sa.Text(), nullable=True),
            sa.Column("context_json", sa.Text(), nullable=True),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("duration_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.ForeignKeyConstraint(["workflow_id"], ["workflows.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("run_uid", name="uq_workflow_runs_run_uid"),
        )
        op.create_index("ix_workflow_runs_workflow_id", "workflow_runs", ["workflow_id"])
        op.create_index("ix_workflow_runs_status", "workflow_runs", ["status"])

    if "workflow_run_steps" not in tables:
        op.create_table(
            "workflow_run_steps",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("run_id", sa.Integer(), nullable=False),
            sa.Column("seq", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("module", sa.String(length=64), nullable=False),
            sa.Column("step_name", sa.String(length=255), nullable=False),
            sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
            sa.Column("message", sa.Text(), nullable=True),
            sa.Column("detail_json", sa.Text(), nullable=True),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("duration_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.ForeignKeyConstraint(["run_id"], ["workflow_runs.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_workflow_run_steps_run_id", "workflow_run_steps", ["run_id"])


def downgrade() -> None:
    bind = op.get_bind()
    tables = set(inspect(bind).get_table_names())
    for name in ("workflow_run_steps", "workflow_runs", "workflows"):
        if name in tables:
            op.drop_table(name)
