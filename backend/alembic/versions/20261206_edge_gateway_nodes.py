"""External Edge Protocol v1: 新增 edge_gateway_nodes 外部边缘网关节点表（SQLite / MySQL 8.0 双库幂等）。

Revision ID: 20261206_edge_gateway_nodes
Revises: 20261206_monitor_source_mode
Create Date: 2026-12-06 22:00:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20261206_edge_gateway_nodes"
down_revision = "20261206_monitor_source_mode"
branch_labels = None
depends_on = None


def _table_exists(insp: sa.Inspector, table_name: str) -> bool:
    return table_name in set(insp.get_table_names())


def _index_exists(insp: sa.Inspector, table_name: str, index_name: str) -> bool:
    if not _table_exists(insp, table_name):
        return False
    return any(idx.get("name") == index_name for idx in insp.get_indexes(table_name))


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not _table_exists(insp, "edge_gateway_nodes"):
        op.create_table(
            "edge_gateway_nodes",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("node_id", sa.String(length=64), nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("secret_encrypted", sa.Text(), nullable=False),
            sa.Column("scope", sa.String(length=32), nullable=False, server_default="redirect_only"),
            sa.Column("invalidate_webhook_url", sa.String(length=512), nullable=True),
            sa.Column("allowed_cidrs", sa.String(length=512), nullable=True),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default="1"),
            sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_ip", sa.String(length=64), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sqlite_autoincrement=True,
        )
    if not _index_exists(insp, "edge_gateway_nodes", "ix_edge_gateway_nodes_node_id"):
        op.create_index(
            "ix_edge_gateway_nodes_node_id",
            "edge_gateway_nodes",
            ["node_id"],
            unique=True,
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if _table_exists(insp, "edge_gateway_nodes"):
        if _index_exists(insp, "edge_gateway_nodes", "ix_edge_gateway_nodes_node_id"):
            op.drop_index("ix_edge_gateway_nodes_node_id", table_name="edge_gateway_nodes")
        op.drop_table("edge_gateway_nodes")
