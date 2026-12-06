"""v2.48.0: 为 monitor_sources 增加 monitor_mode 列（分网盘自适应监控策略）。

默认值为 'auto'（按网盘类型自动匹配最优监控策略：115 生活事件 / 本地 watchdog 实时监听 /
天翼·移动·阿里 mtime 剪枝 / 百度子目录 listall / 夸克·UC·123 倒序轮询+站内直推），
支持手动切回 'full_poll' 标准全树轮询。兼容 SQLite / MySQL 8.0 双库幂等升降级。

Revision ID: 20261206_monitor_source_mode
Revises: 20260915_lsdir_cache_pick_code_hash
Create Date: 2026-12-06 12:25:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20261206_monitor_source_mode"
down_revision = "20260915_lsdir_cache_pick_code_hash"
branch_labels = None
depends_on = None


def _table_exists(insp: sa.Inspector, table_name: str) -> bool:
    return table_name in set(insp.get_table_names())


def _column_exists(insp: sa.Inspector, table_name: str, col_name: str) -> bool:
    return any(c["name"] == col_name for c in insp.get_columns(table_name))


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not _table_exists(insp, "monitor_sources"):
        return
    if not _column_exists(insp, "monitor_sources", "monitor_mode"):
        op.add_column(
            "monitor_sources",
            sa.Column("monitor_mode", sa.String(length=32), nullable=False, server_default="auto"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not _table_exists(insp, "monitor_sources"):
        return
    if _column_exists(insp, "monitor_sources", "monitor_mode"):
        op.drop_column("monitor_sources", "monitor_mode")
