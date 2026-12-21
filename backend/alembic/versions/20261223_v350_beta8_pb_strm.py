"""Expand drive_account_lsdir_cache for beta.8 PB-scale embedded Go STRM engine."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "20261223_v350_beta8_pb_strm"
down_revision = "20261222_v350_drama_cutover"
branch_labels = None
depends_on = None


def _existing_columns(table_name: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(table_name):
        return set()
    return {col["name"] for col in inspector.get_columns(table_name)}


def upgrade() -> None:
    cols = _existing_columns("drive_account_lsdir_cache")
    if not cols:
        return
    with op.batch_alter_table("drive_account_lsdir_cache") as batch_op:
        if "source_epoch" not in cols:
            batch_op.add_column(
                sa.Column("source_epoch", sa.BigInteger(), nullable=False, server_default="0")
            )
        if "seen_gen" not in cols:
            batch_op.add_column(
                sa.Column("seen_gen", sa.BigInteger(), nullable=False, server_default="0")
            )
        if "full_path_overflow" not in cols:
            batch_op.add_column(sa.Column("full_path_overflow", sa.Text(), nullable=True))


def downgrade() -> None:
    cols = _existing_columns("drive_account_lsdir_cache")
    if not cols:
        return
    with op.batch_alter_table("drive_account_lsdir_cache") as batch_op:
        if "full_path_overflow" in cols:
            batch_op.drop_column("full_path_overflow")
        if "seen_gen" in cols:
            batch_op.drop_column("seen_gen")
        if "source_epoch" in cols:
            batch_op.drop_column("source_epoch")
