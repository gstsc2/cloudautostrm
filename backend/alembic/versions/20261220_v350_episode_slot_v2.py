"""Expand episode progress without scanning or changing the legacy index."""
from alembic import op
import sqlalchemy as sa

revision = "20261220_v350_episode_slot_v2"
down_revision = "20261219_v350_credential_epoch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("drama_episode_progress_index_v2"):
        op.create_table(
            "drama_episode_progress_index_v2",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("task_id", sa.Integer(), nullable=False),
            sa.Column("work_key", sa.String(256), nullable=False),
            sa.Column("slot_schema_version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("slot_hash", sa.String(64), nullable=False),
            sa.Column("replica_hash", sa.String(64), nullable=False),
            sa.Column("season", sa.Integer(), nullable=False),
            sa.Column("episode", sa.Integer(), nullable=True),
            sa.Column("episode_end", sa.Integer(), nullable=True),
            sa.Column("period_raw", sa.String(128), nullable=True),
            sa.Column("content_variant", sa.String(32), nullable=False, server_default="main"),
            sa.Column("edition", sa.String(128), nullable=False, server_default=""),
            sa.Column("part", sa.String(64), nullable=False, server_default=""),
            sa.Column("hdr_bucket", sa.String(32), nullable=False, server_default="sdr"),
            sa.Column("quality_rank", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("account_id", sa.Integer(), nullable=True),
            sa.Column("fid", sa.String(128), nullable=True),
            sa.Column("file_size", sa.BigInteger(), nullable=True),
            sa.Column("full_path", sa.String(2048).with_variant(sa.String(750), "mysql"), nullable=True),
            sa.Column("verification_state", sa.String(24), nullable=False),
            sa.Column("source_kind", sa.String(32), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("task_id", "slot_hash", "replica_hash", name="uq_drama_ep_prog_v2_task_slot_replica"),
        )
    if not inspector.has_table("drama_episode_slot_backfill_state"):
        op.create_table(
            "drama_episode_slot_backfill_state",
            sa.Column("task_id", sa.Integer(), primary_key=True, autoincrement=False),
            sa.Column("status", sa.String(24), nullable=False, server_default="unmigrated"),
            sa.Column("last_cursor_id", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("v1_rows_seen", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("v2_rows_written", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("conflict_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("schema_version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
    if not inspector.has_table("drama_episode_slot_conflicts"):
        op.create_table(
            "drama_episode_slot_conflicts",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("task_id", sa.Integer(), nullable=False),
            sa.Column("conflict_code", sa.String(48), nullable=False),
            sa.Column("v1_row_id", sa.Integer(), nullable=True),
            sa.Column("account_id", sa.Integer(), nullable=True),
            sa.Column("fid", sa.String(128), nullable=True),
            sa.Column("detail_json", sa.Text(), nullable=False),
            sa.Column("resolved", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
    # MySQL commits DDL implicitly. Repair missing indexes on a partial retry.
    for table, name, columns in (
        ("drama_episode_progress_index_v2", "ix_drama_ep_prog_v2_account_fid", ["account_id", "fid"]),
        ("drama_episode_slot_backfill_state", "ix_drama_slot_state_status", ["status", "task_id"]),
        ("drama_episode_slot_conflicts", "ix_drama_slot_conflict_pending", ["task_id", "resolved"]),
        ("drama_episode_slot_conflicts", "ix_drama_slot_conflict_source", ["task_id", "v1_row_id"]),
    ):
        if name not in {idx["name"] for idx in inspector.get_indexes(table)}:
            op.create_index(name, table, columns)


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table in (
        "drama_episode_slot_conflicts",
        "drama_episode_slot_backfill_state",
        "drama_episode_progress_index_v2",
    ):
        if inspector.has_table(table):
            op.drop_table(table)
