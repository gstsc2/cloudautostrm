"""Per-task read routes, idempotent operations and in-flight writer leases."""
from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class DramaSlotCutoverControl(Base):
    __tablename__ = "drama_slot_cutover_controls"
    __table_args__ = (
        sa.Index("ix_drama_cutover_phase_lease", "phase", "lease_until"),
    )

    task_id: Mapped[int] = mapped_column(sa.Integer(), primary_key=True, autoincrement=False)
    task_uid: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    read_route: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    phase: Mapped[str] = mapped_column(sa.String(24), nullable=False)
    route_epoch: Mapped[int] = mapped_column(sa.BigInteger(), nullable=False)
    data_epoch: Mapped[int] = mapped_column(sa.BigInteger(), nullable=False)
    fence_epoch: Mapped[int] = mapped_column(sa.BigInteger(), nullable=False)
    active_op_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    owner_token: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    last_verified_digest: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)


class DramaSlotCutoverOp(Base):
    __tablename__ = "drama_slot_cutover_ops"
    __table_args__ = (
        sa.UniqueConstraint("task_uid", "idempotency_hash", name="uq_drama_cutover_ops_uid_idem"),
        sa.Index("ix_drama_cutover_ops_task_created", "task_id", "created_at"),
    )

    op_id: Mapped[str] = mapped_column(sa.String(36), primary_key=True)
    task_id: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    task_uid: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    action: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    idempotency_hash: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    request_hash: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    preview_digest: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    binding_version: Mapped[int] = mapped_column(sa.BigInteger(), nullable=False)
    from_epoch: Mapped[int] = mapped_column(sa.BigInteger(), nullable=False)
    to_epoch: Mapped[int] = mapped_column(sa.BigInteger(), nullable=False)
    status: Mapped[str] = mapped_column(sa.String(24), nullable=False)
    result_json: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)


class DramaSlotWriterLease(Base):
    __tablename__ = "drama_slot_writer_leases"
    __table_args__ = (
        sa.Index("ix_drama_writer_leases_task_until", "task_id", "lease_until"),
    )

    lease_id: Mapped[str] = mapped_column(sa.String(36), primary_key=True)
    task_id: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    task_uid: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    fence_epoch: Mapped[int] = mapped_column(sa.BigInteger(), nullable=False)
    owner_token: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    writer_kind: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    heartbeat_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    lease_until: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
