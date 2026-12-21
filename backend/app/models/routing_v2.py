"""Routing control plane. Hash indexes keep long or case-sensitive keys portable."""
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class RoutingPolicyRevision(Base):
    __tablename__ = "routing_policy_revisions"

    revision: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    checksum: Mapped[str] = mapped_column(sa.String(64))
    policy_json: Mapped[str] = mapped_column(sa.Text)
    legacy_json: Mapped[str] = mapped_column(sa.Text)
    applied_go_revision: Mapped[int] = mapped_column(sa.Integer)
    authority_epoch: Mapped[int] = mapped_column(sa.Integer)
    go_snapshot_error: Mapped[str] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, server_default=sa.func.now())
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime, server_default=sa.func.now(), onupdate=sa.func.now())


class AdmissionSecurityLedger(Base):
    __tablename__ = "admission_security_ledger"
    __table_args__ = (
        sa.Index("ix_ledger_account_charges", "account_id", "kind", "created_at", "cost"),
        sa.Index("ix_ledger_account_windows", "account_id", "kind", "expires_at_unix", "viewer_egress"),
        sa.Index("ix_ledger_physical_windows", "physical_uid", "kind", "expires_at_unix"),
        sa.Index("ix_ledger_retention", "kind", "created_at"),
    )

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    entry_hash: Mapped[str] = mapped_column(sa.String(64), unique=True)
    entry_key: Mapped[str] = mapped_column(sa.String(128))
    permit_id: Mapped[str] = mapped_column(sa.String(128))
    authority_epoch: Mapped[int] = mapped_column(sa.Integer)
    policy_revision: Mapped[int] = mapped_column(sa.Integer)
    account_id: Mapped[int] = mapped_column(sa.Integer, index=True)
    physical_uid: Mapped[str | None] = mapped_column(sa.String(128), index=True)
    drive_type: Mapped[str] = mapped_column(sa.String(32))
    kind: Mapped[str] = mapped_column(sa.String(32))
    state: Mapped[str] = mapped_column(sa.String(24))
    viewer_egress: Mapped[str] = mapped_column(sa.String(64))
    egress_trust: Mapped[str] = mapped_column(sa.String(32))
    channel: Mapped[str] = mapped_column(sa.String(32))
    operation: Mapped[str] = mapped_column(sa.String(48))
    cost: Mapped[int] = mapped_column(sa.Integer)
    expires_at_unix: Mapped[int] = mapped_column(sa.BigInteger, index=True)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, server_default=sa.func.now())
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime, server_default=sa.func.now(), onupdate=sa.func.now())


class ReplicaOperationJob(Base):
    __tablename__ = "replica_operation_jobs"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    __table_args__ = (sa.Index("ix_replica_jobs_due", "state", "next_retry_at", "target_account_id"),)
    next_retry_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    lease_until: Mapped[datetime | None] = mapped_column(sa.DateTime)
    retry_count: Mapped[int] = mapped_column(sa.Integer, default=0, server_default="0")
    dedupe_hash: Mapped[str] = mapped_column(sa.String(64), unique=True)
    dedupe_key: Mapped[str] = mapped_column(sa.Text)
    drive_type: Mapped[str] = mapped_column(sa.String(32))
    source_account_id: Mapped[int] = mapped_column(sa.Integer)
    source_fid: Mapped[str] = mapped_column(sa.String(128))
    source_version: Mapped[str] = mapped_column(sa.String(128))
    target_account_id: Mapped[int] = mapped_column(sa.Integer)
    job_type: Mapped[str] = mapped_column(sa.String(32))
    state: Mapped[str] = mapped_column(sa.String(32), index=True)
    priority: Mapped[str] = mapped_column(sa.String(8))
    attempts: Mapped[int] = mapped_column(sa.Integer)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, server_default=sa.func.now())
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime, server_default=sa.func.now(), onupdate=sa.func.now())


class PlaybackTempShare(Base):
    __tablename__ = "playback_temp_shares"
    __table_args__ = (
        sa.UniqueConstraint("master_account_id", "share_id", name="uq_temp_share_account"),
        sa.Index("ix_temp_shares_due", "state", "next_retry_at", "expires_at"),
    )

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    master_account_id: Mapped[int] = mapped_column(sa.Integer)
    share_id: Mapped[str] = mapped_column(sa.String(256))
    drive_type: Mapped[str] = mapped_column(sa.String(32))
    state: Mapped[str] = mapped_column(sa.String(24), default="active")
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime)
    next_retry_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    retry_count: Mapped[int] = mapped_column(sa.Integer, default=0, server_default="0")
    last_error: Mapped[str] = mapped_column(sa.String(128), default="")
    operation_id: Mapped[str | None] = mapped_column(sa.String(32))
    source_digest: Mapped[str | None] = mapped_column(sa.String(64))
    created_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    lease_token: Mapped[str | None] = mapped_column(sa.String(32))


class ContentEquivalenceLink(Base):
    __tablename__ = "content_equivalence_links"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    link_hash: Mapped[str] = mapped_column(sa.String(64), unique=True)
    source_account_id: Mapped[int] = mapped_column(sa.Integer, index=True)
    source_fid: Mapped[str] = mapped_column(sa.String(128))
    source_version: Mapped[str] = mapped_column(sa.String(128))
    target_account_id: Mapped[int] = mapped_column(sa.Integer)
    target_fid: Mapped[str] = mapped_column(sa.String(128))
    target_version: Mapped[str] = mapped_column(sa.String(128))
    tier: Mapped[str] = mapped_column(sa.String(16))
    file_size: Mapped[int] = mapped_column(sa.BigInteger)
    content_hash: Mapped[str] = mapped_column(sa.String(128))
    lineage_verified: Mapped[bool] = mapped_column(sa.Boolean)
    completion_verified: Mapped[bool] = mapped_column(sa.Boolean)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, server_default=sa.func.now())
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime, server_default=sa.func.now(), onupdate=sa.func.now())


class Pan123TempReplica(Base):
    __tablename__ = "pan123_temp_replicas"

    account_id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    fid: Mapped[str] = mapped_column(sa.String(128), primary_key=True)
    dir_fid: Mapped[str] = mapped_column(sa.String(128))
    name: Mapped[str] = mapped_column(sa.String(512))
    size: Mapped[int] = mapped_column(sa.BigInteger)
    etag: Mapped[str] = mapped_column(sa.String(128))
    created_at: Mapped[int] = mapped_column(sa.BigInteger)
    last_used_at: Mapped[int] = mapped_column(sa.BigInteger)
