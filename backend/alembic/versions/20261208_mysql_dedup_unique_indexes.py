"""清理 MySQL 8.0 上历史遗留的重复唯一索引（sync_plugin_definitions.plugin_key、system_configs.config_key）。

说明：
- 早期迁移同时定义了匿名 `sa.UniqueConstraint(...)` 与显式唯一索引 `ix_*`；
- SQLite 下表级 UNIQUE 为匿名 autoindex，不产生重复索引；
- MySQL 8.0 下 `UniqueConstraint` 会生成同名唯一索引 `plugin_key` / `config_key`，与 `ix_*` 重复并造成 `compare_metadata` 漂移；
- 本迁移仅在 MySQL 方言下、且确认对应 `ix_*` 唯一索引已存在时幂等移除冗余索引，SQLite 下无操作。

Revision ID: 20261208_mysql_dedup_unique_indexes
Revises: 20261207_drive_probe_signin_opt
Create Date: 2026-12-08 01:30:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20261208_mysql_dedup_unique_indexes"
down_revision = "20261207_drive_probe_signin_opt"
branch_labels = None
depends_on = None

_TARGETS: tuple[tuple[str, str, str, str], ...] = (
    ("sync_plugin_definitions", "plugin_key", "ix_sync_plugin_definitions_plugin_key", "plugin_key"),
    ("system_configs", "config_key", "ix_system_configs_config_key", "config_key"),
)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "mysql":
        return
    insp = sa.inspect(bind)
    existing_tables = set(insp.get_table_names())
    for table_name, legacy_idx, canonical_idx, _col_name in _TARGETS:
        if table_name not in existing_tables:
            continue
        indexes = {ix["name"]: ix for ix in insp.get_indexes(table_name) if ix.get("name")}
        canonical = indexes.get(canonical_idx)
        if legacy_idx in indexes and canonical is not None and bool(canonical.get("unique")):
            op.drop_index(legacy_idx, table_name=table_name)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "mysql":
        return
    insp = sa.inspect(bind)
    existing_tables = set(insp.get_table_names())
    for table_name, legacy_idx, _canonical_idx, col_name in _TARGETS:
        if table_name not in existing_tables:
            continue
        index_names = {ix["name"] for ix in insp.get_indexes(table_name) if ix.get("name")}
        if legacy_idx not in index_names:
            op.create_unique_constraint(legacy_idx, table_name, [col_name])
