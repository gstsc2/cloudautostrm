"""drop workflow tables after removing workflow orchestration

Revision ID: 20260913_drop_workflows_tables
Revises: 20260912_schema_align_bigint
Create Date: 2026-12-04 20:22:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20260913_drop_workflows_tables"
down_revision = "20260912_schema_align_bigint"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    # Drop child / lock tables first to satisfy MySQL FK ordering
    for tbl in ("workflow_task_locks", "workflow_run_steps", "workflow_runs", "workflows"):
        if tbl in tables:
            op.drop_table(tbl)


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "workflows" not in tables:
        op.create_table(
            "workflows",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("uid", sa.String(length=64), nullable=False, unique=True),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("description", sa.String(length=512), nullable=True),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("1")),
            sa.Column("trigger_type", sa.String(length=32), nullable=False, server_default=sa.text("'manual'")),
            sa.Column("crontab", sa.String(length=128), nullable=True),
            sa.Column("timezone", sa.String(length=64), nullable=False, server_default=sa.text("'Asia/Shanghai'")),
            sa.Column("hook_task_uids_json", sa.Text(), nullable=True),
            sa.Column("hook_require_new_files", sa.Boolean(), nullable=False, server_default=sa.text("1")),
            sa.Column("webhook_token", sa.String(length=128), nullable=True),
            sa.Column("on_failure", sa.String(length=16), nullable=False, server_default=sa.text("'stop'")),
            sa.Column("steps_json", sa.Text(), nullable=True),
            sa.Column("last_run_at", sa.DateTime(), nullable=True),
            sa.Column("last_status", sa.String(length=32), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )

    if "workflow_runs" not in tables:
        op.create_table(
            "workflow_runs",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("run_uid", sa.String(length=64), nullable=False, unique=True),
            sa.Column("workflow_id", sa.Integer(), nullable=False),
            sa.Column("trigger_source", sa.String(length=64), nullable=False, server_default=sa.text("'manual'")),
            sa.Column("status", sa.String(length=32), nullable=False, server_default=sa.text("'running'")),
            sa.Column("started_at", sa.DateTime(), nullable=False),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
            sa.Column("summary", sa.String(length=512), nullable=True),
            sa.Column("context_json", sa.Text(), nullable=True),
            sa.Column("error_message", sa.Text(), nullable=True),
        )

    if "workflow_run_steps" not in tables:
        op.create_table(
            "workflow_run_steps",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("run_id", sa.Integer(), nullable=False),
            sa.Column("step_index", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("module", sa.String(length=64), nullable=False),
            sa.Column("step_name", sa.String(length=128), nullable=True),
            sa.Column("status", sa.String(length=32), nullable=False, server_default=sa.text("'pending'")),
            sa.Column("started_at", sa.DateTime(), nullable=True),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
            sa.Column("summary", sa.String(length=512), nullable=True),
            sa.Column("output_json", sa.Text(), nullable=True),
            sa.Column("error_message", sa.Text(), nullable=True),
        )

    if "workflow_task_locks" not in tables:
        op.create_table(
            "workflow_task_locks",
            sa.Column("workflow_id", sa.Integer(), primary_key=True),
            sa.Column("owner", sa.String(length=128), nullable=False),
            sa.Column("run_uid", sa.String(length=64), nullable=True),
            sa.Column("acquired_at", sa.DateTime(), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
        )
