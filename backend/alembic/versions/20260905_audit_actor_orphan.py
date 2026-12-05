"""clean up remaining FK orphan rows including audit_logs.actor_user_id (R2-107)

Revision ID: 20260905_audit_actor_orphan
Revises: 20260904_fk_orphan_cleanup
Create Date: 2026-11-28 16:25:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20260905_audit_actor_orphan"
down_revision = "20260904_fk_orphan_cleanup"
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

    # 1. 显式清理所有已知 SET NULL 外键（保留历史记录，仅将悬空外键置空，含 audit_logs.actor_user_id -> users.id）
    set_null_checks: tuple[tuple[str, str, str, str], ...] = (
        ("audit_logs", "actor_user_id", "users", "id"),
        ("monitor_organize_overrides", "file_record_id", "monitor_file_records", "id"),
        ("task_savepath_snapshots", "last_execution_id", "task_executions", "id"),
        ("task_savepath_snapshots", "task_execution_id", "task_executions", "id"),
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

    # 2. 显式补齐 20260904 未列举的 CASCADE 子表外键
    extra_cascade_checks: tuple[tuple[str, str, str, str], ...] = (
        ("workflow_run_steps", "run_id", "workflow_runs", "id"),
        ("workflow_task_locks", "workflow_id", "workflows", "id"),
        ("monitor_organize_overrides", "task_id", "monitor_organize_tasks", "id"),
        ("monitor_organize_task_locks", "task_id", "monitor_organize_tasks", "id"),
        ("drive_account_token_locks", "account_id", "drive_accounts", "id"),
        ("media_refresh_logs", "target_id", "external_media_targets", "id"),
        ("plugin_configs", "plugin_definition_id", "plugin_definitions", "id"),
        ("sync_plugin_configs", "sync_plugin_definition_id", "sync_plugin_definitions", "id"),
        ("sync_execution_files", "sync_execution_id", "sync_executions", "id"),
        ("sync_file_snapshots", "sync_task_id", "sync_tasks", "id"),
        ("sync_task_locks", "sync_task_id", "sync_tasks", "id"),
    )
    for child, fk_col, parent, ref_col in extra_cascade_checks:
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

    # 3. 动态全表外键兜底扫描（最多 3 轮处理级联孙表），确保 PRAGMA foreign_key_check 100% 归零
    insp = sa.inspect(bind)
    all_tables = sorted(insp.get_table_names())
    fk_plan: list[tuple[str, str, str, str, bool]] = []
    for tbl in all_tables:
        cols_meta = {str(c.get("name") or ""): c for c in insp.get_columns(tbl)}
        for fk in insp.get_foreign_keys(tbl):
            lcols = fk.get("constrained_columns") or []
            rcols = fk.get("referred_columns") or []
            rtbl = fk.get("referred_table")
            if len(lcols) != 1 or len(rcols) != 1 or not rtbl or rtbl not in all_tables:
                continue
            lcol, rcol = str(lcols[0]), str(rcols[0])
            col_info = cols_meta.get(lcol) or {}
            ondelete = str((fk.get("options") or {}).get("ondelete") or "").upper()
            use_set_null = bool(col_info.get("nullable")) and (ondelete == "SET NULL" or tbl == "audit_logs")
            fk_plan.append((tbl, lcol, str(rtbl), rcol, use_set_null))

    for _pass in range(3):
        changed = 0
        for tbl, lcol, rtbl, rcol, use_set_null in fk_plan:
            q_tbl = prep.quote(tbl)
            q_lcol = prep.quote(lcol)
            q_rtbl = prep.quote(rtbl)
            q_rcol = prep.quote(rcol)
            # MySQL 8.0 默认 derived_merge=on 会合并单层派生表仍报 ER_UPDATE_TABLE_USED (1093)；
            # 使用 SELECT DISTINCT 强制物化派生表，兼容 SQLite、MySQL 8.0 与 MariaDB。
            ref_subquery = (
                f"SELECT _fk_ref.{q_rcol} FROM (SELECT DISTINCT {q_rcol} FROM {q_rtbl}) AS _fk_ref"
                if tbl == rtbl
                else f"SELECT {q_rcol} FROM {q_rtbl}"
            )
            if use_set_null:
                res = bind.execute(
                    sa.text(
                        f"UPDATE {q_tbl} SET {q_lcol} = NULL "
                        f"WHERE {q_lcol} IS NOT NULL AND {q_lcol} NOT IN ({ref_subquery})"
                    )
                )
            else:
                res = bind.execute(
                    sa.text(
                        f"DELETE FROM {q_tbl} "
                        f"WHERE {q_lcol} IS NOT NULL AND {q_lcol} NOT IN ({ref_subquery})"
                    )
                )
            changed += max(0, int(res.rowcount or 0))
        if changed == 0:
            break


def downgrade() -> None:
    # 孤儿外键治理属幂等数据清理，降级不恢复悬空引用
    pass
