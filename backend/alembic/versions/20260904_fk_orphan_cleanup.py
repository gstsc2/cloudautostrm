"""clean up orphan FK rows before enabling SQLite PRAGMA foreign_keys=ON (R2-95)

Revision ID: 20260904_fk_orphan_cleanup
Revises: 20260903_ui_ack_state
Create Date: 2026-11-28 15:35:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20260904_fk_orphan_cleanup"
down_revision = "20260903_ui_ack_state"
branch_labels = None
depends_on = None


def _has_table_and_cols(bind, table: str, cols: tuple[str, ...]) -> bool:
    insp = sa.inspect(bind)
    if not insp.has_table(table):
        return False
    existing = {str(c.get("name") or "") for c in insp.get_columns(table)}
    return all(col in existing for col in cols)


def upgrade() -> None:
    bind = op.get_bind()
    prep = bind.dialect.identifier_preparer

    # 1. SET NULL 语义外键：悬空引用置为 NULL
    set_null_checks: tuple[tuple[str, str, str, str], ...] = (
        ("task_savepath_snapshots", "drive_account_id", "drive_accounts", "id"),
    )
    for child, fk_col, parent, ref_col in set_null_checks:
        if _has_table_and_cols(bind, child, (fk_col,)) and _has_table_and_cols(bind, parent, (ref_col,)):
            q_child = prep.quote(child)
            q_fk_col = prep.quote(fk_col)
            q_parent = prep.quote(parent)
            q_ref_col = prep.quote(ref_col)
            bind.execute(
                sa.text(
                    f"UPDATE {q_child} SET {q_fk_col} = NULL "
                    f"WHERE {q_fk_col} IS NOT NULL AND {q_fk_col} NOT IN (SELECT {q_ref_col} FROM {q_parent})"
                )
            )

    # 2. CASCADE 语义外键：按依赖顺序清理悬空子行（SQLite / MySQL 8.0 均兼容）
    cascade_checks: tuple[tuple[str, str, str, str], ...] = (
        ("task_execution_files", "execution_id", "task_executions", "id"),
        ("task_execution_log_entries", "execution_id", "task_executions", "id"),
        ("task_executions", "task_id", "tasks", "id"),
        ("task_savepath_snapshots", "task_uid", "tasks", "task_uid"),
        ("sync_execution_log_entries", "execution_id", "sync_executions", "id"),
        ("sync_executions", "sync_task_id", "sync_tasks", "id"),
        ("sync_task_drama_links", "sync_task_uid", "sync_tasks", "uid"),
        ("sync_task_drama_links", "task_uid", "tasks", "task_uid"),
        ("monitor_organize_plan_items", "run_id", "monitor_organize_runs", "id"),
        ("monitor_organize_runs", "task_id", "monitor_organize_tasks", "id"),
        ("monitor_organize_tasks", "source_id", "monitor_sources", "id"),
        ("monitor_file_records", "source_id", "monitor_sources", "id"),
        ("workflow_runs", "workflow_id", "workflows", "id"),
        ("operation_log_entries", "log_id", "operation_logs", "id"),
        ("rss_items", "subscription_id", "rss_subscriptions", "id"),
        ("douban_subscription_items", "subscription_id", "douban_subscriptions", "id"),
        ("drive_account_lsdir_cache", "account_id", "drive_accounts", "id"),
        ("user_roles", "user_id", "users", "id"),
        ("user_roles", "role_id", "roles", "id"),
        ("role_permissions", "role_id", "roles", "id"),
        ("role_permissions", "permission_id", "permissions", "id"),
        ("refresh_tokens", "user_id", "users", "id"),
    )
    for child, fk_col, parent, ref_col in cascade_checks:
        if _has_table_and_cols(bind, child, (fk_col,)) and _has_table_and_cols(bind, parent, (ref_col,)):
            q_child = prep.quote(child)
            q_fk_col = prep.quote(fk_col)
            q_parent = prep.quote(parent)
            q_ref_col = prep.quote(ref_col)
            bind.execute(
                sa.text(
                    f"DELETE FROM {q_child} "
                    f"WHERE {q_fk_col} IS NOT NULL AND {q_fk_col} NOT IN (SELECT {q_ref_col} FROM {q_parent})"
                )
            )


def downgrade() -> None:
    # 孤儿行清理属幂等数据治理，降级不恢复孤儿数据
    pass
