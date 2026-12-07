"""External Edge Protocol v1.1: 扩展 edge_gateway_nodes 心跳遥测、Webhook 回执、节点治理与双密钥宽限字段（SQLite / MySQL 8.0 双库幂等）。

Revision ID: 20261207_edge_gateway_v11
Revises: 20261206_edge_gateway_nodes
Create Date: 2026-12-07 00:40:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20261207_edge_gateway_v11"
down_revision = "20261206_edge_gateway_nodes"
branch_labels = None
depends_on = None

_TABLE_NAME = "edge_gateway_nodes"
_GROUP_INDEX_NAME = "ix_edge_gateway_nodes_group_name"


def _table_exists(insp: sa.Inspector, table_name: str) -> bool:
    return table_name in set(insp.get_table_names())


def _column_exists(insp: sa.Inspector, table_name: str, column_name: str) -> bool:
    if not _table_exists(insp, table_name):
        return False
    return any(col.get("name") == column_name for col in insp.get_columns(table_name))


def _index_exists(insp: sa.Inspector, table_name: str, index_name: str) -> bool:
    if not _table_exists(insp, table_name):
        return False
    return any(idx.get("name") == index_name for idx in insp.get_indexes(table_name))


def _new_columns() -> list[sa.Column]:
    return [
        sa.Column("group_name", sa.String(length=64), nullable=True),
        sa.Column("admin_url", sa.String(length=512), nullable=True),
        sa.Column("allowed_drives", sa.String(length=256), nullable=True),
        sa.Column("max_resolve_qps", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("prev_secret_encrypted", sa.Text(), nullable=True),
        sa.Column("prev_secret_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_heartbeat_meta_json", sa.Text(), nullable=True),
        sa.Column("last_webhook_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_webhook_status", sa.String(length=16), nullable=True),
        sa.Column("last_webhook_latency_ms", sa.Integer(), nullable=True),
        sa.Column("last_webhook_error", sa.String(length=256), nullable=True),
        sa.Column("consecutive_webhook_failures", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("offline_alerted_at", sa.DateTime(timezone=True), nullable=True),
    ]


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not _table_exists(insp, _TABLE_NAME):
        return

    for col in _new_columns():
        if not _column_exists(insp, _TABLE_NAME, col.name):
            op.add_column(_TABLE_NAME, col)

    insp = sa.inspect(bind)
    if not _index_exists(insp, _TABLE_NAME, _GROUP_INDEX_NAME):
        op.create_index(
            _GROUP_INDEX_NAME,
            _TABLE_NAME,
            ["group_name"],
            unique=False,
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not _table_exists(insp, _TABLE_NAME):
        return

    if _index_exists(insp, _TABLE_NAME, _GROUP_INDEX_NAME):
        op.drop_index(_GROUP_INDEX_NAME, table_name=_TABLE_NAME)

    existing_cols = {col.get("name") for col in insp.get_columns(_TABLE_NAME)}
    drop_names = [col.name for col in reversed(_new_columns()) if col.name in existing_cols]
    if not drop_names:
        return

    with op.batch_alter_table(_TABLE_NAME) as batch_op:
        for col_name in drop_names:
            batch_op.drop_column(col_name)
