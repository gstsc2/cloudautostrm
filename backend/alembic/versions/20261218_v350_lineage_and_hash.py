"""Persist ingest lineage and conflict-aware media fingerprints."""

from alembic import op
import sqlalchemy as sa

revision = "20261218_v350_lineage_and_hash"
down_revision = "20261217_v340_episode_groups"
branch_labels = None
depends_on = None

_PATH = sa.String(2048).with_variant(sa.String(750), "mysql")
_INDEXES = {
    "media_ingest_lineage": {
        "ix_media_lineage_acc_fid": ["account_id", "fid"],
        "ix_media_lineage_tmdb": ["tmdb_id", "season", "episode"],
        "ix_media_lineage_source_ref": ["source_ref_hash"],
        "ix_media_lineage_status_updated": ["status", "updated_at"],
    },
    "media_hash_fingerprints": {
        "ix_media_fp_tmdb": ["tmdb_id"],
        "ix_media_fp_status": ["status"],
    },
}


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("media_ingest_lineage"):
        op.create_table(
            "media_ingest_lineage",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("lineage_key_hash", sa.String(64), nullable=False),
            sa.Column("account_id", sa.Integer(), nullable=False),
            sa.Column("drive_type", sa.String(32), nullable=False, server_default=""),
            sa.Column("fid", sa.String(128), nullable=False, server_default=""),
            sa.Column("source_kind", sa.String(32), nullable=False, server_default="unknown"),
            sa.Column("source_ref_hash", sa.String(64), nullable=True),
            sa.Column("source_ref_display", sa.String(255), nullable=True),
            sa.Column("source_task_id", sa.Integer(), nullable=True),
            sa.Column("origin_path", _PATH, nullable=True),
            sa.Column("target_path", _PATH, nullable=True),
            sa.Column("strm_rel_path", _PATH, nullable=True),
            sa.Column("file_size", sa.BigInteger(), nullable=False, server_default="0"),
            sa.Column("content_hash_algo", sa.String(32), nullable=True),
            sa.Column("content_hash", sa.String(128), nullable=True),
            sa.Column("tmdb_id", sa.String(64), nullable=True),
            sa.Column("media_type", sa.String(16), nullable=True),
            sa.Column("season", sa.Integer(), nullable=True),
            sa.Column("episode", sa.Integer(), nullable=True),
            sa.Column("identify_layer", sa.String(8), nullable=True),
            sa.Column("identify_confidence", sa.Float(), nullable=False, server_default="0"),
            sa.Column("status", sa.String(16), nullable=False, server_default="active"),
            sa.Column("revoked_reason", sa.String(255), nullable=True),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("lineage_key_hash", name="uq_media_ingest_lineage_key"),
        )
    if not inspector.has_table("media_hash_fingerprints"):
        op.create_table(
            "media_hash_fingerprints",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("fingerprint_hash", sa.String(64), nullable=False),
            sa.Column("hash_algo", sa.String(32), nullable=False),
            sa.Column("hash_value", sa.String(128), nullable=False),
            sa.Column("file_size", sa.BigInteger(), nullable=False),
            sa.Column("tmdb_id", sa.String(64), nullable=True),
            sa.Column("media_type", sa.String(16), nullable=True),
            sa.Column("season", sa.Integer(), nullable=True),
            sa.Column("episode", sa.Integer(), nullable=True),
            sa.Column("title", sa.String(255), nullable=True),
            sa.Column("trust_layer", sa.String(8), nullable=False, server_default="L5"),
            sa.Column("hit_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("conflict_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("status", sa.String(16), nullable=False, server_default="active"),
            sa.Column("source_lineage_id", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("fingerprint_hash", name="uq_media_hash_fingerprints_fp"),
        )
    for table, indexes in _INDEXES.items():
        existing = {idx["name"] for idx in inspector.get_indexes(table)}
        for name, columns in indexes.items():
            if name not in existing:
                op.create_index(name, table, columns)


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table, indexes in reversed(_INDEXES.items()):
        if inspector.has_table(table):
            existing = {idx["name"] for idx in inspector.get_indexes(table)}
            for name in indexes:
                if name in existing:
                    op.drop_index(name, table_name=table)
            op.drop_table(table)
