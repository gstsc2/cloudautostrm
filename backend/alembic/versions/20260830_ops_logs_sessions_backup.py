"""F-037 运行日志中心 + F-005 工作流跨进程锁 + F-053/L4 播放会话字段（SQLite & MySQL 8.0 双库幂等迁移）。"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20260830_ops_logs_sessions_backup"
down_revision = "20260829_monitor_locks_and_crypto"
branch_labels = None
depends_on = None


def _has_table(conn, name: str) -> bool:
    return sa.inspect(conn).has_table(name)


def _has_column(conn, table: str, column: str) -> bool:
    if not _has_table(conn, table):
        return False
    return any(col["name"] == column for col in sa.inspect(conn).get_columns(table))


def _has_index(conn, table: str, index_name: str) -> bool:
    if not _has_table(conn, table):
        return False
    return any(idx["name"] == index_name for idx in sa.inspect(conn).get_indexes(table))


def upgrade() -> None:
    conn = op.get_bind()

    if not _has_table(conn, "operation_logs"):
        op.create_table(
            "operation_logs",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column("module", sa.String(length=48), nullable=False),
            sa.Column("action", sa.String(length=64), nullable=False),
            sa.Column("target_type", sa.String(length=48), nullable=True),
            sa.Column("target_id", sa.String(length=128), nullable=True),
            sa.Column("target_name", sa.String(length=255), nullable=True),
            sa.Column("trigger", sa.String(length=32), nullable=False, server_default="manual"),
            sa.Column("status", sa.String(length=16), nullable=False, server_default="running"),
            sa.Column("summary", sa.Text(), nullable=True),
            sa.Column("detail_json", sa.Text(), nullable=True),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("duration_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("started_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_operation_logs_module", "operation_logs", ["module"])
        op.create_index("ix_operation_logs_action", "operation_logs", ["action"])
        op.create_index("ix_operation_logs_trigger", "operation_logs", ["trigger"])
        op.create_index("ix_operation_logs_status", "operation_logs", ["status"])
        op.create_index("ix_operation_logs_started_at", "operation_logs", ["started_at"])

    if not _has_table(conn, "operation_log_entries"):
        op.create_table(
            "operation_log_entries",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column(
                "log_id",
                sa.Integer(),
                sa.ForeignKey("operation_logs.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("seq", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("level", sa.String(length=16), nullable=False, server_default="INFO"),
            sa.Column("stage", sa.String(length=64), nullable=True),
            sa.Column("message", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_operation_log_entries_log_id", "operation_log_entries", ["log_id"])

    if not _has_table(conn, "workflow_task_locks"):
        op.create_table(
            "workflow_task_locks",
            sa.Column(
                "workflow_id",
                sa.Integer(),
                sa.ForeignKey("workflows.id", ondelete="CASCADE"),
                primary_key=True,
                nullable=False,
            ),
            sa.Column("run_id", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("owner", sa.String(length=64), nullable=False),
            sa.Column("stop_requested", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("locked_at_epoch", sa.Float(), nullable=False),
            sa.Column("expires_at_epoch", sa.Float(), nullable=False),
        )
        op.create_index("ix_workflow_task_locks_run_id", "workflow_task_locks", ["run_id"])

    if _has_table(conn, "playback_records"):
        add_cols = [
            ("session_id", sa.Column("session_id", sa.String(length=64), nullable=True)),
            ("method", sa.Column("method", sa.String(length=16), nullable=True)),
            ("bytes_sent", sa.Column("bytes_sent", sa.BigInteger(), nullable=True)),
            ("resolve_ok", sa.Column("resolve_ok", sa.Boolean(), nullable=True)),
            ("resolve_reason", sa.Column("resolve_reason", sa.String(length=255), nullable=True)),
        ]
        missing_cols = [(name, col) for name, col in add_cols if not _has_column(conn, "playback_records", name)]
        if missing_cols:
            with op.batch_alter_table("playback_records") as batch_op:
                for _name, col in missing_cols:
                    batch_op.add_column(col)
        if not _has_index(conn, "playback_records", "ix_playback_records_session_id"):
            op.create_index("ix_playback_records_session_id", "playback_records", ["session_id"])


def downgrade() -> None:
    conn = op.get_bind()

    if _has_table(conn, "playback_records"):
        if _has_index(conn, "playback_records", "ix_playback_records_session_id"):
            op.drop_index("ix_playback_records_session_id", table_name="playback_records")
        existing = [
            name
            for name in ("resolve_reason", "resolve_ok", "bytes_sent", "method", "session_id")
            if _has_column(conn, "playback_records", name)
        ]
        if existing:
            with op.batch_alter_table("playback_records") as batch_op:
                for name in existing:
                    batch_op.drop_column(name)

    if _has_table(conn, "workflow_task_locks"):
        if _has_index(conn, "workflow_task_locks", "ix_workflow_task_locks_run_id"):
            op.drop_index("ix_workflow_task_locks_run_id", table_name="workflow_task_locks")
        op.drop_table("workflow_task_locks")

    if _has_table(conn, "operation_log_entries"):
        if _has_index(conn, "operation_log_entries", "ix_operation_log_entries_log_id"):
            op.drop_index("ix_operation_log_entries_log_id", table_name="operation_log_entries")
        op.drop_table("operation_log_entries")

    if _has_table(conn, "operation_logs"):
        for idx in (
            "ix_operation_logs_started_at",
            "ix_operation_logs_status",
            "ix_operation_logs_trigger",
            "ix_operation_logs_action",
            "ix_operation_logs_module",
        ):
            if _has_index(conn, "operation_logs", idx):
                op.drop_index(idx, table_name="operation_logs")
        op.drop_table("operation_logs")
