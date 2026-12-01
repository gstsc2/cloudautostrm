"""监控整理闭环补强：人工覆盖锁定 + 伴随字幕联动 + 质量预检查标记

变更清单：
1. 新表 `monitor_organize_overrides`（按 `(task_id, fid)` 唯一保存人工覆盖与锁定）
2. `monitor_organize_tasks` 新增 `move_sidecars`、`sidecar_exts`
3. `monitor_organize_plan_items` 新增 `is_override`、`quality_flag`

全部先判存在，upgrade / downgrade 幂等。

Revision ID: 20260824_organize_loop
Revises: 20260823_media_post
Create Date: 2026-11-27 10:55:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "20260824_organize_loop"
down_revision = "20260823_media_post"
branch_labels = None
depends_on = None

_OVERRIDES = "monitor_organize_overrides"
_TASKS = "monitor_organize_tasks"
_ITEMS = "monitor_organize_plan_items"


def _columns(inspector, table_name: str) -> set[str]:
    try:
        return {col["name"] for col in inspector.get_columns(table_name)}
    except Exception:
        return set()


def _indexes(inspector, table_name: str) -> set[str]:
    try:
        return {idx["name"] for idx in inspector.get_indexes(table_name)}
    except Exception:
        return set()


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())

    # 1. monitor_organize_overrides
    if _OVERRIDES not in tables:
        op.create_table(
            _OVERRIDES,
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("task_id", sa.Integer(), nullable=False),
            sa.Column("file_record_id", sa.Integer(), nullable=True),
            sa.Column("fid", sa.String(length=128), nullable=False),
            sa.Column("origin_name", sa.String(length=512), nullable=True),
            sa.Column("media_type", sa.String(length=8), nullable=True),
            sa.Column("title", sa.String(length=512), nullable=True),
            sa.Column("year", sa.Integer(), nullable=True),
            sa.Column("season", sa.Integer(), nullable=True),
            sa.Column("episode", sa.Integer(), nullable=True),
            sa.Column("tmdb_id", sa.Integer(), nullable=True),
            sa.Column("category", sa.String(length=128), nullable=True),
            sa.Column("skip", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("locked", sa.Boolean(), nullable=False, server_default="1"),
            sa.Column("note", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["task_id"], [f"{_TASKS}.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["file_record_id"], ["monitor_file_records.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("task_id", "fid", name="uq_monitor_organize_overrides_task_fid"),
        )
        op.create_index("ix_monitor_organize_overrides_task_id", _OVERRIDES, ["task_id"], unique=False)
        op.create_index("ix_monitor_organize_overrides_file_record_id", _OVERRIDES, ["file_record_id"], unique=False)
        op.create_index("ix_monitor_organize_overrides_fid", _OVERRIDES, ["fid"], unique=False)
    else:
        idxs = _indexes(inspector, _OVERRIDES)
        for name, cols in (
            ("ix_monitor_organize_overrides_task_id", ["task_id"]),
            ("ix_monitor_organize_overrides_file_record_id", ["file_record_id"]),
            ("ix_monitor_organize_overrides_fid", ["fid"]),
        ):
            if name not in idxs:
                op.create_index(name, _OVERRIDES, cols, unique=False)

    # 2. monitor_organize_tasks 新增列
    if _TASKS in tables:
        cols = _columns(inspector, _TASKS)
        if "move_sidecars" not in cols:
            op.add_column(_TASKS, sa.Column("move_sidecars", sa.Boolean(), nullable=False, server_default="0"))
        if "sidecar_exts" not in cols:
            op.add_column(_TASKS, sa.Column("sidecar_exts", sa.String(length=255), nullable=True))

    # 3. monitor_organize_plan_items 新增列
    if _ITEMS in tables:
        cols = _columns(inspector, _ITEMS)
        if "is_override" not in cols:
            op.add_column(_ITEMS, sa.Column("is_override", sa.Boolean(), nullable=False, server_default="0"))
        if "quality_flag" not in cols:
            op.add_column(_ITEMS, sa.Column("quality_flag", sa.String(length=32), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())

    if _ITEMS in tables:
        cols = _columns(inspector, _ITEMS)
        with op.batch_alter_table(_ITEMS) as batch_op:
            if "quality_flag" in cols:
                batch_op.drop_column("quality_flag")
            if "is_override" in cols:
                batch_op.drop_column("is_override")

    if _TASKS in tables:
        cols = _columns(inspector, _TASKS)
        with op.batch_alter_table(_TASKS) as batch_op:
            if "sidecar_exts" in cols:
                batch_op.drop_column("sidecar_exts")
            if "move_sidecars" in cols:
                batch_op.drop_column("move_sidecars")

    if _OVERRIDES in tables:
        op.drop_table(_OVERRIDES)
