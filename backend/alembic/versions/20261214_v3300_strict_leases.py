"""v3.3.0 Stage 2: 新增双库持久化严格 302 租约表 `dl2_strict_leases`（SQLite / MySQL 8.0 幂等）。

Revision ID: 20261214_v3300_strict_leases
Revises: 20261211_v3000_merge_dl302_cas_tables
Create Date: 2026-12-14 07:45:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20261214_v3300_strict_leases"
down_revision = "20261211_v3000_merge_dl302_cas_tables"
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
    if not _table_exists(insp, "dl2_strict_leases"):
        op.create_table(
            "dl2_strict_leases",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("account_id", sa.Integer(), nullable=False),
            sa.Column("drive_key", sa.String(length=32), nullable=False),
            sa.Column("viewer_key", sa.String(length=128), nullable=False),
            sa.Column("client_ip", sa.String(length=64), nullable=False),
            sa.Column("device_id", sa.String(length=128), nullable=False),
            sa.Column("path_hash", sa.String(length=64), nullable=False),
            sa.Column("state", sa.String(length=24), nullable=False),
            sa.Column("cache_valid_until", sa.DateTime(), nullable=True),
            sa.Column("upstream_valid_until", sa.DateTime(), nullable=True),
            sa.Column("lease_hold_until", sa.DateTime(), nullable=False),
            sa.Column("replica_protect_until", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("account_id", "viewer_key", name="uq_dl2_strict_leases_acc_viewer"),
            sqlite_autoincrement=True,
        )
    insp = sa.inspect(bind)
    if not _index_exists(insp, "dl2_strict_leases", "ix_dl2_strict_leases_account_id"):
        op.create_index("ix_dl2_strict_leases_account_id", "dl2_strict_leases", ["account_id"], unique=False)
    if not _index_exists(insp, "dl2_strict_leases", "ix_dl2_strict_leases_acc_hold"):
        op.create_index(
            "ix_dl2_strict_leases_acc_hold",
            "dl2_strict_leases",
            ["account_id", "state", "lease_hold_until"],
            unique=False,
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if _table_exists(insp, "dl2_strict_leases"):
        if _index_exists(insp, "dl2_strict_leases", "ix_dl2_strict_leases_acc_hold"):
            op.drop_index("ix_dl2_strict_leases_acc_hold", table_name="dl2_strict_leases")
        if _index_exists(insp, "dl2_strict_leases", "ix_dl2_strict_leases_account_id"):
            op.drop_index("ix_dl2_strict_leases_account_id", table_name="dl2_strict_leases")
        op.drop_table("dl2_strict_leases")
