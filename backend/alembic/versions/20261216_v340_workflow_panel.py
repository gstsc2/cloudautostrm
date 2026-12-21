"""Workflow definitions and execution timelines."""
from alembic import op
import sqlalchemy as sa

revision = "20261216_v340_workflow_panel"
down_revision = "20261215_r2_physical_uid"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("workflow_definitions"):
        op.create_table(
            "workflow_definitions",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("name", sa.String(128), nullable=False),
            sa.Column("description", sa.String(512)),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("1")),
            sa.Column("trigger_type", sa.String(32), nullable=False, server_default=sa.text("'manual'")),
            sa.Column("trigger_config_json", sa.Text(), nullable=False),
            sa.Column("steps_json", sa.Text(), nullable=False),
            sa.Column("preset_key", sa.String(64)),
            sa.Column("last_run_status", sa.String(32)),
            sa.Column("last_run_at", sa.DateTime()),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sqlite_autoincrement=True,
        )
        op.create_index("ix_workflow_definitions_trigger_enabled", "workflow_definitions", ["trigger_type", "enabled"])
        op.create_index("ix_workflow_definitions_preset_key", "workflow_definitions", ["preset_key"])
    if not inspector.has_table("workflow_runs"):
        op.create_table(
            "workflow_runs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("workflow_id", sa.Integer(), sa.ForeignKey("workflow_definitions.id", ondelete="CASCADE"), nullable=False),
            sa.Column("trigger_source", sa.String(64), nullable=False, server_default=sa.text("'manual'")),
            sa.Column("status", sa.String(32), nullable=False, server_default=sa.text("'running'")),
            sa.Column("started_at", sa.DateTime(), nullable=False),
            sa.Column("finished_at", sa.DateTime()),
            sa.Column("duration_ms", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("step_results_json", sa.Text(), nullable=False),
            sa.Column("error_message", sa.Text()),
            sqlite_autoincrement=True,
        )
        op.create_index("ix_workflow_runs_wf_started", "workflow_runs", ["workflow_id", "started_at"])
        op.create_index("ix_workflow_runs_status", "workflow_runs", ["status"])


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table in ("workflow_runs", "workflow_definitions"):
        if inspector.has_table(table):
            op.drop_table(table)
