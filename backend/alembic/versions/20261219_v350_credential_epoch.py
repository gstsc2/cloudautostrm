"""Fence playback by explicit account credential changes."""

from alembic import op
import sqlalchemy as sa

revision = "20261219_v350_credential_epoch"
down_revision = "20261218_v350_lineage_and_hash"
branch_labels = None
depends_on = None


def _has_epoch() -> bool:
    columns = sa.inspect(op.get_bind()).get_columns("drive_accounts")
    return any(column["name"] == "credential_epoch" for column in columns)


def upgrade() -> None:
    if not _has_epoch():
        op.add_column("drive_accounts", sa.Column("credential_epoch", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    if _has_epoch():
        op.drop_column("drive_accounts", "credential_epoch")
