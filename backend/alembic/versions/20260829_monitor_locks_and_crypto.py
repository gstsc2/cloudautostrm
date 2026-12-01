"""监控整理跨进程锁表 `monitor_organize_task_locks` + 凭据加密列宽适配（`workflows.webhook_token` → TEXT）。"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20260829_monitor_locks_and_crypto"
down_revision = "20260828_workflows"
branch_labels = None
depends_on = None


def _has_table(conn, name: str) -> bool:
    return sa.inspect(conn).has_table(name)


def upgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn, "monitor_organize_task_locks"):
        op.create_table(
            "monitor_organize_task_locks",
            sa.Column(
                "task_id",
                sa.Integer(),
                sa.ForeignKey("monitor_organize_tasks.id", ondelete="CASCADE"),
                primary_key=True,
                nullable=False,
            ),
            sa.Column("run_id", sa.Integer(), nullable=False),
            sa.Column("owner", sa.String(length=64), nullable=False),
            sa.Column("stop_requested", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("locked_at_epoch", sa.Float(), nullable=False),
            sa.Column("expires_at_epoch", sa.Float(), nullable=False),
        )
        op.create_index("ix_monitor_organize_task_locks_run_id", "monitor_organize_task_locks", ["run_id"])

    if _has_table(conn, "workflows"):
        with op.batch_alter_table("workflows") as batch_op:
            batch_op.alter_column(
                "webhook_token",
                existing_type=sa.String(length=128),
                type_=sa.Text(),
                existing_nullable=True,
            )


def downgrade() -> None:
    conn = op.get_bind()
    if _has_table(conn, "workflows"):
        with op.batch_alter_table("workflows") as batch_op:
            batch_op.alter_column(
                "webhook_token",
                existing_type=sa.Text(),
                type_=sa.String(length=128),
                existing_nullable=True,
            )

    if _has_table(conn, "monitor_organize_task_locks"):
        op.drop_index("ix_monitor_organize_task_locks_run_id", table_name="monitor_organize_task_locks")
        op.drop_table("monitor_organize_task_locks")
