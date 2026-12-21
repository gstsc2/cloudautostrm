"""Expand drama cutover and progress evidence without changing existing routes."""
from alembic import op
import sqlalchemy as sa

revision = "20261222_v350_drama_cutover"
down_revision = "20261221_v350_storage_envelope_and_strm_overflow"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("drama_slot_cutover_controls"):
        op.create_table(
            "drama_slot_cutover_controls",
            sa.Column("task_id", sa.Integer(), primary_key=True, autoincrement=False),
            sa.Column("task_uid", sa.String(64), nullable=False),
            sa.Column("read_route", sa.String(16), nullable=False),
            sa.Column("phase", sa.String(24), nullable=False),
            sa.Column("route_epoch", sa.BigInteger(), nullable=False),
            sa.Column("data_epoch", sa.BigInteger(), nullable=False),
            sa.Column("fence_epoch", sa.BigInteger(), nullable=False),
            sa.Column("active_op_id", sa.String(36), nullable=True),
            sa.Column("owner_token", sa.String(64), nullable=True),
            sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_verified_digest", sa.String(64), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    if not inspector.has_table("drama_slot_cutover_ops"):
        op.create_table(
            "drama_slot_cutover_ops",
            sa.Column("op_id", sa.String(36), primary_key=True),
            sa.Column("task_id", sa.Integer(), nullable=False),
            sa.Column("task_uid", sa.String(64), nullable=False),
            sa.Column("action", sa.String(16), nullable=False),
            sa.Column("idempotency_hash", sa.String(64), nullable=False),
            sa.Column("request_hash", sa.String(64), nullable=False),
            sa.Column("preview_digest", sa.String(64), nullable=False),
            sa.Column("binding_version", sa.BigInteger(), nullable=False),
            sa.Column("from_epoch", sa.BigInteger(), nullable=False),
            sa.Column("to_epoch", sa.BigInteger(), nullable=False),
            sa.Column("status", sa.String(24), nullable=False),
            sa.Column("result_json", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("task_uid", "idempotency_hash", name="uq_drama_cutover_ops_uid_idem"),
        )
    if not inspector.has_table("drama_slot_writer_leases"):
        op.create_table(
            "drama_slot_writer_leases",
            sa.Column("lease_id", sa.String(36), primary_key=True),
            sa.Column("task_id", sa.Integer(), nullable=False),
            sa.Column("task_uid", sa.String(64), nullable=False),
            sa.Column("fence_epoch", sa.BigInteger(), nullable=False),
            sa.Column("owner_token", sa.String(64), nullable=False),
            sa.Column("writer_kind", sa.String(32), nullable=False),
            sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("lease_until", sa.DateTime(timezone=True), nullable=False),
        )
    if not inspector.has_table("drama_progress_marks"):
        op.create_table(
            "drama_progress_marks",
            sa.Column("task_id", sa.Integer(), primary_key=True, autoincrement=False),
            sa.Column("task_uid", sa.String(64), nullable=False),
            sa.Column("scope_hash", sa.String(64), nullable=False),
            sa.Column("binding_version", sa.BigInteger(), nullable=False),
            sa.Column("anchor_fid_hash", sa.String(64), nullable=True),
            sa.Column("anchor_season", sa.Integer(), nullable=True),
            sa.Column("anchor_episode", sa.Integer(), nullable=True),
            sa.Column("anchor_state", sa.String(24), nullable=False),
            sa.Column("snapshot_epoch", sa.BigInteger(), nullable=False),
            sa.Column("retire_epoch", sa.BigInteger(), nullable=False),
            sa.Column("evidence_state", sa.String(24), nullable=False),
            sa.Column("last_good_json", sa.Text(), nullable=False),
            sa.Column("retired_pairs_json", sa.Text(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )

    # MySQL can commit CREATE TABLE before a later CREATE INDEX fails.
    for table, name, columns in (
        ("drama_slot_cutover_controls", "ix_drama_cutover_phase_lease", ["phase", "lease_until"]),
        ("drama_slot_cutover_ops", "ix_drama_cutover_ops_task_created", ["task_id", "created_at"]),
        ("drama_slot_writer_leases", "ix_drama_writer_leases_task_until", ["task_id", "lease_until"]),
    ):
        if name not in {index["name"] for index in inspector.get_indexes(table)}:
            op.create_index(name, table, columns)


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table in (
        "drama_progress_marks",
        "drama_slot_writer_leases",
        "drama_slot_cutover_ops",
        "drama_slot_cutover_controls",
    ):
        if inspector.has_table(table):
            op.drop_table(table)
