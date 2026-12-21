"""Durable policy, admission, replica work and evidence for routing v2."""
from alembic import op
import sqlalchemy as sa

revision = "20261215_v330_routing_v2"
down_revision = "20261214_v3300_strict_leases"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("routing_policy_revisions"):
        op.create_table(
            "routing_policy_revisions",
            sa.Column("revision", sa.Integer, nullable=False, primary_key=True),
            sa.Column("checksum", sa.String(64), nullable=False),
            sa.Column("policy_json", sa.Text, nullable=False),
            sa.Column("legacy_json", sa.Text, nullable=False),
            sa.Column("applied_go_revision", sa.Integer, nullable=False),
            sa.Column("authority_epoch", sa.Integer, nullable=False),
            sa.Column("go_snapshot_error", sa.Text, nullable=False),
            sa.Column("created_at", sa.DateTime, nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime, nullable=False, server_default=sa.func.now()),
        )
    if not inspector.has_table("admission_security_ledger"):
        op.create_table(
            "admission_security_ledger",
            sa.Column("id", sa.Integer, nullable=False, primary_key=True),
            sa.Column("entry_hash", sa.String(64), nullable=False, unique=True),
            sa.Column("entry_key", sa.String(128), nullable=False),
            sa.Column("permit_id", sa.String(128), nullable=False),
            sa.Column("authority_epoch", sa.Integer, nullable=False),
            sa.Column("policy_revision", sa.Integer, nullable=False),
            sa.Column("account_id", sa.Integer, nullable=False),
            sa.Column("drive_type", sa.String(32), nullable=False),
            sa.Column("kind", sa.String(32), nullable=False),
            sa.Column("state", sa.String(24), nullable=False),
            sa.Column("viewer_egress", sa.String(64), nullable=False),
            sa.Column("egress_trust", sa.String(32), nullable=False),
            sa.Column("channel", sa.String(32), nullable=False),
            sa.Column("operation", sa.String(48), nullable=False),
            sa.Column("cost", sa.Integer, nullable=False),
            sa.Column("expires_at_unix", sa.BigInteger, nullable=False),
            sa.Column("created_at", sa.DateTime, nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime, nullable=False, server_default=sa.func.now()),
        )
    if "ix_admission_security_ledger_account_id" not in {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("admission_security_ledger")}:
        op.create_index("ix_admission_security_ledger_account_id", "admission_security_ledger", ["account_id"])
    if "ix_admission_security_ledger_expires_at_unix" not in {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("admission_security_ledger")}:
        op.create_index("ix_admission_security_ledger_expires_at_unix", "admission_security_ledger", ["expires_at_unix"])
    if not inspector.has_table("replica_operation_jobs"):
        op.create_table(
            "replica_operation_jobs",
            sa.Column("id", sa.Integer, nullable=False, primary_key=True),
            sa.Column("dedupe_hash", sa.String(64), nullable=False, unique=True),
            sa.Column("dedupe_key", sa.Text, nullable=False),
            sa.Column("drive_type", sa.String(32), nullable=False),
            sa.Column("source_account_id", sa.Integer, nullable=False),
            sa.Column("source_fid", sa.String(128), nullable=False),
            sa.Column("source_version", sa.String(128), nullable=False),
            sa.Column("target_account_id", sa.Integer, nullable=False),
            sa.Column("job_type", sa.String(32), nullable=False),
            sa.Column("state", sa.String(32), nullable=False),
            sa.Column("priority", sa.String(8), nullable=False),
            sa.Column("attempts", sa.Integer, nullable=False),
            sa.Column("created_at", sa.DateTime, nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime, nullable=False, server_default=sa.func.now()),
        )
    if "ix_replica_operation_jobs_state" not in {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("replica_operation_jobs")}:
        op.create_index("ix_replica_operation_jobs_state", "replica_operation_jobs", ["state"])
    if not inspector.has_table("content_equivalence_links"):
        op.create_table(
            "content_equivalence_links",
            sa.Column("id", sa.Integer, nullable=False, primary_key=True),
            sa.Column("link_hash", sa.String(64), nullable=False, unique=True),
            sa.Column("source_account_id", sa.Integer, nullable=False),
            sa.Column("source_fid", sa.String(128), nullable=False),
            sa.Column("source_version", sa.String(128), nullable=False),
            sa.Column("target_account_id", sa.Integer, nullable=False),
            sa.Column("target_fid", sa.String(128), nullable=False),
            sa.Column("target_version", sa.String(128), nullable=False),
            sa.Column("tier", sa.String(16), nullable=False),
            sa.Column("file_size", sa.BigInteger, nullable=False),
            sa.Column("content_hash", sa.String(128), nullable=False),
            sa.Column("lineage_verified", sa.Boolean, nullable=False),
            sa.Column("completion_verified", sa.Boolean, nullable=False),
            sa.Column("created_at", sa.DateTime, nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime, nullable=False, server_default=sa.func.now()),
        )
    if "ix_content_equivalence_links_source_account_id" not in {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("content_equivalence_links")}:
        op.create_index("ix_content_equivalence_links_source_account_id", "content_equivalence_links", ["source_account_id"])


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("content_equivalence_links"):
        op.drop_table("content_equivalence_links")
    if inspector.has_table("replica_operation_jobs"):
        op.drop_table("replica_operation_jobs")
    if inspector.has_table("admission_security_ledger"):
        op.drop_table("admission_security_ledger")
    if inspector.has_table("routing_policy_revisions"):
        op.drop_table("routing_policy_revisions")
