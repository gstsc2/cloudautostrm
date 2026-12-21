"""Expand only. No legacy manifest reads or path rewrites."""

from alembic import op
import sqlalchemy as sa

revision = "20261221_v350_storage_envelope_and_strm_overflow"
down_revision = "20261220_v350_episode_slot_v2"
branch_labels = None
depends_on = None

_TABLE = "storage_mutation_envelopes"
_INDEX = "ix_storage_mutation_envelopes_state_updated"
_MANIFEST = "strm_manifest_entries"


def _has_overflow(inspector):
    return any(c["name"] == "rel_path_overflow" for c in inspector.get_columns(_MANIFEST))


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(_TABLE):
        op.create_table(
            _TABLE,
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("operation_id", sa.String(64), nullable=False),
            sa.Column("source_kind", sa.String(64), nullable=False),
            sa.Column("state", sa.String(32), nullable=False),
            sa.Column("account_id", sa.Integer, nullable=True),
            sa.Column("target_account_id", sa.Integer, nullable=True),
            sa.Column("created_json", sa.Text(), nullable=True),
            sa.Column("removed_json", sa.Text(), nullable=True),
            sa.Column("retry_count", sa.Integer, nullable=False, server_default="0"),
            sa.Column("last_error", sa.String(2000).with_variant(sa.String(750), "mysql"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("operation_id", name="uq_storage_mutation_envelopes_op_id"),
        )
    if not any(i["name"] == _INDEX for i in inspector.get_indexes(_TABLE)):
        op.create_index(_INDEX, _TABLE, ["state", "updated_at"])
    if not _has_overflow(inspector):
        op.add_column(_MANIFEST, sa.Column("rel_path_overflow", sa.Text(), nullable=True))


def downgrade():
    inspector = sa.inspect(op.get_bind())
    if _has_overflow(inspector):
        op.drop_column(_MANIFEST, "rel_path_overflow")
    if inspector.has_table(_TABLE):
        op.drop_table(_TABLE)
