"""monitor organize（云盘监控整理模块）

新增 6 张表：监控源 / 文件指纹 / 整理任务 / 运行记录 / 计划明细 / 分类规则。
downgrade 按反序删表；全部先判存在，保证重复执行幂等。

Revision ID: 20260820_monitor_organize
Revises: 20260731_tasks_add_shareurl_list
Create Date: 2026-07-06 00:00:00.000000

"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision = "20260820_monitor_organize"
down_revision = "20260731_tasks_add_shareurl_list"
branch_labels = None
depends_on = None


def _index_exists(inspector, table_name: str, index_name: str) -> bool:
    try:
        return index_name in {idx["name"] for idx in inspector.get_indexes(table_name)}
    except Exception:
        return False


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    existing_tables = set(inspector.get_table_names())

    # 1. 监控源
    if "monitor_sources" not in existing_tables:
        op.create_table(
            "monitor_sources",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("account_name", sa.String(length=128), nullable=False),
            sa.Column("dir_path", sa.Text(), nullable=False),
            sa.Column("recursive", sa.Boolean(), nullable=False, server_default="1"),
            sa.Column("poll_seconds", sa.Integer(), nullable=False, server_default="600"),
            sa.Column("video_exts", sa.String(length=255), nullable=True),
            sa.Column("exclude_keywords", sa.Text(), nullable=True),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default="1"),
            sa.Column("last_scan_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_scan_summary", sa.Text(), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_monitor_sources_account_name", "monitor_sources", ["account_name"], unique=False)

    # 2. 文件指纹记录（(source_id, fid) 唯一）
    if "monitor_file_records" not in existing_tables:
        op.create_table(
            "monitor_file_records",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("source_id", sa.Integer(), nullable=False),
            sa.Column("fid", sa.String(length=128), nullable=False),
            sa.Column("name", sa.String(length=512), nullable=False),
            sa.Column("rel_path", sa.Text(), nullable=False),
            sa.Column("parent_rel", sa.String(length=1024), nullable=False, server_default=""),
            sa.Column("size", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("updated_at_raw", sa.String(length=64), nullable=True),
            sa.Column("fingerprint", sa.String(length=160), nullable=False, server_default=""),
            sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
            sa.Column("identified_json", sa.Text(), nullable=True),
            sa.Column("plan_json", sa.Text(), nullable=True),
            sa.Column("dest_path", sa.Text(), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("scanned_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["source_id"], ["monitor_sources.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("source_id", "fid", name="uq_monitor_file_records_source_fid"),
        )
        op.create_index("ix_monitor_file_records_source_id", "monitor_file_records", ["source_id"], unique=False)
        op.create_index("ix_monitor_file_records_fid", "monitor_file_records", ["fid"], unique=False)
        op.create_index("ix_monitor_file_records_status", "monitor_file_records", ["status"], unique=False)

    # 3. 整理任务
    if "monitor_organize_tasks" not in existing_tables:
        op.create_table(
            "monitor_organize_tasks",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("source_id", sa.Integer(), nullable=False),
            sa.Column("target_root", sa.Text(), nullable=False),
            sa.Column("mode", sa.String(length=16), nullable=False, server_default="dry_run"),
            sa.Column("conflict_policy", sa.String(length=16), nullable=False, server_default="skip"),
            sa.Column("action_type", sa.String(length=16), nullable=False, server_default="move"),
            sa.Column("media_type", sa.String(length=16), nullable=False, server_default="auto"),
            sa.Column("dir_layout", sa.String(length=16), nullable=False, server_default="auto"),
            sa.Column("no_new_dirs", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("use_tmdb", sa.Boolean(), nullable=False, server_default="1"),
            sa.Column("max_works_per_run", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("movie_dir_template", sa.String(length=255), nullable=True),
            sa.Column("tv_dir_template", sa.String(length=255), nullable=True),
            sa.Column("season_folder_template", sa.String(length=255), nullable=True),
            sa.Column("ai_enabled", sa.Boolean(), nullable=False, server_default="1"),
            sa.Column("words_replace", sa.Text(), nullable=True),
            sa.Column("tv_rename_template", sa.String(length=255), nullable=True),
            sa.Column("movie_rename_template", sa.String(length=255), nullable=True),
            sa.Column("refresh_config", sa.Text(), nullable=True),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default="1"),
            sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["source_id"], ["monitor_sources.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_monitor_organize_tasks_source_id", "monitor_organize_tasks", ["source_id"], unique=False)

    # 4. 运行记录
    if "monitor_organize_runs" not in existing_tables:
        op.create_table(
            "monitor_organize_runs",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("task_id", sa.Integer(), nullable=False),
            sa.Column("source_id", sa.Integer(), nullable=False),
            sa.Column("mode", sa.String(length=16), nullable=False, server_default="dry_run"),
            sa.Column("status", sa.String(length=16), nullable=False, server_default="running"),
            sa.Column("trigger", sa.String(length=16), nullable=False, server_default="manual"),
            sa.Column("stats_json", sa.Text(), nullable=True),
            sa.Column("log_text", sa.Text(), nullable=True),
            sa.Column("message", sa.Text(), nullable=True),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["task_id"], ["monitor_organize_tasks.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_monitor_organize_runs_task_id", "monitor_organize_runs", ["task_id"], unique=False)
        op.create_index("ix_monitor_organize_runs_source_id", "monitor_organize_runs", ["source_id"], unique=False)
        op.create_index("ix_monitor_organize_runs_status", "monitor_organize_runs", ["status"], unique=False)

    # 5. 计划明细
    if "monitor_organize_plan_items" not in existing_tables:
        op.create_table(
            "monitor_organize_plan_items",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("run_id", sa.Integer(), nullable=False),
            sa.Column("file_record_id", sa.Integer(), nullable=True),
            sa.Column("fid", sa.String(length=128), nullable=False),
            sa.Column("origin_name", sa.String(length=512), nullable=False),
            sa.Column("origin_path", sa.Text(), nullable=False),
            sa.Column("action", sa.String(length=16), nullable=False, server_default="none"),
            sa.Column("status", sa.String(length=16), nullable=False, server_default="planned"),
            sa.Column("media_type", sa.String(length=8), nullable=True),
            sa.Column("title", sa.String(length=512), nullable=True),
            sa.Column("year", sa.Integer(), nullable=True),
            sa.Column("season", sa.Integer(), nullable=True),
            sa.Column("episode", sa.Integer(), nullable=True),
            sa.Column("tmdb_id", sa.Integer(), nullable=True),
            sa.Column("category", sa.String(length=128), nullable=True),
            sa.Column("target_dir", sa.Text(), nullable=True),
            sa.Column("target_name", sa.String(length=512), nullable=True),
            sa.Column("identify_stage", sa.String(length=16), nullable=True),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["run_id"], ["monitor_organize_runs.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_monitor_organize_plan_items_run_id", "monitor_organize_plan_items", ["run_id"], unique=False)
        op.create_index("ix_monitor_organize_plan_items_status", "monitor_organize_plan_items", ["status"], unique=False)

    # 6. 分类规则
    if "category_rules" not in existing_tables:
        op.create_table(
            "category_rules",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("media_type", sa.String(length=8), nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("target", sa.Text(), nullable=False),
            sa.Column("match_json", sa.Text(), nullable=True),
            sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default="1"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_category_rules_media_type", "category_rules", ["media_type"], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    existing_tables = set(inspector.get_table_names())

    for table_name in (
        "category_rules",
        "monitor_organize_plan_items",
        "monitor_organize_runs",
        "monitor_organize_tasks",
        "monitor_file_records",
        "monitor_sources",
    ):
        if table_name in existing_tables:
            op.drop_table(table_name)
