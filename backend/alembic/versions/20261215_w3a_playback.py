"""Lease playback copies and durably track temporary shares."""
from alembic import op
import sqlalchemy as sa

revision = "20261215_w3a_playback"
down_revision = "20261215_w1_ledger_indexes"
branch_labels = depends_on = None

JOBS = "replica_operation_jobs"
SHARES = "playback_temp_shares"
COLUMNS = {
    JOBS: (sa.Column("next_retry_at", sa.DateTime()), sa.Column("lease_until", sa.DateTime()),
           sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0")),
    "media_replicas": (*(sa.Column(key, sa.String(128)) for key in ("source_fid", "source_version", "content_hash")),
                       sa.Column("pinned_until", sa.DateTime(timezone=True))),
}


def upgrade():
    inspector = sa.inspect(op.get_bind())
    for table, columns in COLUMNS.items():
        existing = {c["name"] for c in inspector.get_columns(table)}
        for column in columns:
            if column.name not in existing:
                op.add_column(table, column)
    if not inspector.has_table(SHARES):
        op.create_table(SHARES,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("master_account_id", sa.Integer(), nullable=False),
            sa.Column("share_id", sa.String(256), nullable=False),
            sa.Column("drive_type", sa.String(32), nullable=False),
            sa.Column("state", sa.String(24), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("next_retry_at", sa.DateTime()),
            sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_error", sa.String(128), nullable=False),
            sa.Column("lease_token", sa.String(32)),
            sa.UniqueConstraint("master_account_id", "share_id", name="uq_temp_share_account"))
    if "ix_media_replicas_playback_fid" not in {i["name"] for i in inspector.get_indexes("media_replicas")}:
        op.create_index("ix_media_replicas_playback_fid", "media_replicas", ["replica_account_id", "replica_fid"])
    for table, name, last in ((JOBS, "ix_replica_jobs_due", "target_account_id"),
                              (SHARES, "ix_temp_shares_due", "expires_at")):
        if name not in {i["name"] for i in inspector.get_indexes(table)}:
            op.create_index(name, table, ["state", "next_retry_at", last])


def downgrade():
    inspector = sa.inspect(op.get_bind())
    if "ix_media_replicas_playback_fid" in {i["name"] for i in inspector.get_indexes("media_replicas")}:
        op.drop_index("ix_media_replicas_playback_fid", table_name="media_replicas")
    if inspector.has_table(SHARES):
        op.drop_table(SHARES)
    if "ix_replica_jobs_due" in {i["name"] for i in inspector.get_indexes(JOBS)}:
        op.drop_index("ix_replica_jobs_due", table_name=JOBS)
    for table, columns in COLUMNS.items():
        existing = {c["name"] for c in inspector.get_columns(table)}
        for column in columns:
            if column.name in existing:
                op.drop_column(table, column.name)
