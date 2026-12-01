"""schema align and monitor_file_records.size BigInteger

Revision ID: 20260912_schema_align_bigint
Revises: 20260911_ai_agent
Create Date: 2026-12-02 03:15:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20260912_schema_align_bigint"
down_revision = "20260911_ai_agent"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    # 1. P1-7: monitor_file_records.size 升为 64 位 BigInteger（适配 MySQL 8.0 >= 2 GiB 视频文件）
    if "monitor_file_records" in tables:
        cols = {c["name"]: c for c in insp.get_columns("monitor_file_records")}
        size_col = cols.get("size")
        if size_col is not None and not isinstance(size_col["type"], sa.BigInteger):
            if bind.dialect.name == "sqlite":
                with op.batch_alter_table("monitor_file_records", schema=None) as batch_op:
                    batch_op.alter_column(
                        "size",
                        existing_type=sa.Integer(),
                        type_=sa.BigInteger(),
                        existing_nullable=False,
                        existing_server_default=sa.text("0"),
                    )
            else:
                op.alter_column(
                    "monitor_file_records",
                    "size",
                    existing_type=sa.Integer(),
                    type_=sa.BigInteger(),
                    existing_nullable=False,
                    existing_server_default=sa.text("0"),
                )

    # 2. P2-8: 对齐 sync_plugin_definitions.ix_sync_plugin_definitions_plugin_key 为唯一索引
    if "sync_plugin_definitions" in tables:
        indexes = {ix["name"]: ix for ix in insp.get_indexes("sync_plugin_definitions")}
        ix_name = "ix_sync_plugin_definitions_plugin_key"
        existing = indexes.get(ix_name)
        if existing is None:
            op.create_index(ix_name, "sync_plugin_definitions", ["plugin_key"], unique=True)
        elif not bool(existing.get("unique")):
            op.drop_index(ix_name, table_name="sync_plugin_definitions")
            op.create_index(ix_name, "sync_plugin_definitions", ["plugin_key"], unique=True)


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "sync_plugin_definitions" in tables:
        indexes = {ix["name"]: ix for ix in insp.get_indexes("sync_plugin_definitions")}
        ix_name = "ix_sync_plugin_definitions_plugin_key"
        existing = indexes.get(ix_name)
        if existing is not None and bool(existing.get("unique")):
            op.drop_index(ix_name, table_name="sync_plugin_definitions")
            op.create_index(ix_name, "sync_plugin_definitions", ["plugin_key"], unique=False)

    if "monitor_file_records" in tables:
        cols = {c["name"]: c for c in insp.get_columns("monitor_file_records")}
        size_col = cols.get("size")
        if size_col is not None and isinstance(size_col["type"], sa.BigInteger):
            if bind.dialect.name == "sqlite":
                with op.batch_alter_table("monitor_file_records", schema=None) as batch_op:
                    batch_op.alter_column(
                        "size",
                        existing_type=sa.BigInteger(),
                        type_=sa.Integer(),
                        existing_nullable=False,
                        existing_server_default=sa.text("0"),
                    )
            else:
                op.alter_column(
                    "monitor_file_records",
                    "size",
                    existing_type=sa.BigInteger(),
                    type_=sa.Integer(),
                    existing_nullable=False,
                    existing_server_default=sa.text("0"),
                )
