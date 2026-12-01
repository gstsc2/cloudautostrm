"""v2.6.0: STRM 全量/增量同步状态表、监控整理冗余区配置、离线磁力目录停稳判定。

Revision ID: 20260831_strm_sync_redundant_settle
Revises: 20260830_ops_logs_sessions_backup
Create Date: 2026-11-27 21:05:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "20260831_strm_sync_redundant_settle"
down_revision = "20260830_ops_logs_sessions_backup"
branch_labels = None
depends_on = None


def _table_exists(inspector: sa.Inspector, table_name: str) -> bool:
    return table_name in inspector.get_table_names()


def _column_exists(inspector: sa.Inspector, table_name: str, column_name: str) -> bool:
    if not _table_exists(inspector, table_name):
        return False
    return any(col["name"] == column_name for col in inspector.get_columns(table_name))


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not _table_exists(inspector, "strm_sync_state"):
        op.create_table(
            "strm_sync_state",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("account_id", sa.Integer(), nullable=False),
            sa.Column("root_dir", sa.String(length=255), nullable=False),
            sa.Column("last_full_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_incremental_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_mode", sa.String(length=32), nullable=True),
            sa.Column("last_result_json", sa.Text(), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("account_id", "root_dir", name="uq_strm_sync_state_acc_root"),
        )
        op.create_index("ix_strm_sync_state_account_id", "strm_sync_state", ["account_id"], unique=False)

    if _table_exists(inspector, "monitor_sources") and not _column_exists(inspector, "monitor_sources", "settle_scans"):
        op.add_column(
            "monitor_sources",
            sa.Column("settle_scans", sa.Integer(), nullable=False, server_default="0"),
        )

    if _table_exists(inspector, "monitor_file_records") and not _column_exists(
        inspector, "monitor_file_records", "stable_scans"
    ):
        op.add_column(
            "monitor_file_records",
            sa.Column("stable_scans", sa.Integer(), nullable=False, server_default="0"),
        )

    if _table_exists(inspector, "monitor_organize_tasks") and not _column_exists(
        inspector, "monitor_organize_tasks", "redundant_config"
    ):
        op.add_column(
            "monitor_organize_tasks",
            sa.Column("redundant_config", sa.Text(), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if _table_exists(inspector, "monitor_organize_tasks") and _column_exists(
        inspector, "monitor_organize_tasks", "redundant_config"
    ):
        with op.batch_alter_table("monitor_organize_tasks") as batch_op:
            batch_op.drop_column("redundant_config")

    if _table_exists(inspector, "monitor_file_records") and _column_exists(
        inspector, "monitor_file_records", "stable_scans"
    ):
        with op.batch_alter_table("monitor_file_records") as batch_op:
            batch_op.drop_column("stable_scans")

    if _table_exists(inspector, "monitor_sources") and _column_exists(inspector, "monitor_sources", "settle_scans"):
        with op.batch_alter_table("monitor_sources") as batch_op:
            batch_op.drop_column("settle_scans")

    if _table_exists(inspector, "strm_sync_state"):
        op.drop_index("ix_strm_sync_state_account_id", table_name="strm_sync_state")
        op.drop_table("strm_sync_state")
