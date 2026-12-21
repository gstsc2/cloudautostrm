"""Keep physical admission windows and durable remote ownership evidence."""
import sqlalchemy as sa
from alembic import op

revision = "20261215_r2_physical_uid"
down_revision = "20261215_w3a_playback"
branch_labels = depends_on = None
LEDGER = "admission_security_ledger"
TEMP = "pan123_temp_replicas"
COLUMNS = {
    LEDGER: {"physical_uid": sa.String(128)},
    "playback_temp_shares": {"operation_id": sa.String(32), "source_digest": sa.String(64),
                             "created_at": sa.DateTime()},
}
INDEXES = {
    "ix_admission_security_ledger_physical_uid": ["physical_uid"],
    "ix_ledger_physical_windows": ["physical_uid", "kind", "expires_at_unix"],
}


def upgrade():
    inspector = sa.inspect(op.get_bind())
    for table, columns in COLUMNS.items():
        existing = {col["name"] for col in inspector.get_columns(table)}
        for name, kind in columns.items():
            if name not in existing:
                op.add_column(table, sa.Column(name, kind, nullable=True))
    indexes = {i["name"] for i in inspector.get_indexes(LEDGER)}
    for name, fields in INDEXES.items():
        if name not in indexes:
            op.create_index(name, LEDGER, fields)
    if not inspector.has_table(TEMP):
        op.create_table(TEMP,
            sa.Column("account_id", sa.Integer(), primary_key=True),
            sa.Column("fid", sa.String(128), primary_key=True),
            sa.Column("dir_fid", sa.String(128), nullable=False),
            sa.Column("name", sa.String(512), nullable=False),
            sa.Column("size", sa.BigInteger(), nullable=False),
            sa.Column("etag", sa.String(128), nullable=False),
            sa.Column("created_at", sa.BigInteger(), nullable=False),
            sa.Column("last_used_at", sa.BigInteger(), nullable=False))


def downgrade():
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table(TEMP):
        op.drop_table(TEMP)
    indexes = {i["name"] for i in inspector.get_indexes(LEDGER)}
    for name in INDEXES.keys() & indexes:
        op.drop_index(name, table_name=LEDGER)
    for table, columns in COLUMNS.items():
        existing = {col["name"] for col in inspector.get_columns(table)}
        for name in columns.keys() & existing:
            op.drop_column(table, name)
