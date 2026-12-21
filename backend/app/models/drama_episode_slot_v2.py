"""Episode coverage, per-task cutover and replay-safe migration diagnostics."""
from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class DramaEpisodeProgressIndexV2(Base):
    __tablename__ = "drama_episode_progress_index_v2"
    __table_args__ = (
        sa.UniqueConstraint("task_id", "slot_hash", "replica_hash", name="uq_drama_ep_prog_v2_task_slot_replica"),
        sa.Index("ix_drama_ep_prog_v2_account_fid", "account_id", "fid"),
    )

    id: Mapped[int] = mapped_column(sa.Integer(), primary_key=True)
    task_id: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    work_key: Mapped[str] = mapped_column(sa.String(256), nullable=False)
    slot_schema_version: Mapped[int] = mapped_column(sa.Integer(), nullable=False, server_default="1")
    slot_hash: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    replica_hash: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    season: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    episode: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    episode_end: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    period_raw: Mapped[str | None] = mapped_column(sa.String(128), nullable=True)
    content_variant: Mapped[str] = mapped_column(sa.String(32), nullable=False, server_default="main")
    edition: Mapped[str] = mapped_column(sa.String(128), nullable=False, server_default="")
    part: Mapped[str] = mapped_column(sa.String(64), nullable=False, server_default="")
    hdr_bucket: Mapped[str] = mapped_column(sa.String(32), nullable=False, server_default="sdr")
    quality_rank: Mapped[int] = mapped_column(sa.Integer(), nullable=False, server_default="1")
    account_id: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    fid: Mapped[str | None] = mapped_column(sa.String(128), nullable=True)
    file_size: Mapped[int | None] = mapped_column(sa.BigInteger(), nullable=True)
    full_path: Mapped[str | None] = mapped_column(sa.String(2048).with_variant(sa.String(750), "mysql"), nullable=True)
    verification_state: Mapped[str] = mapped_column(sa.String(24), nullable=False)
    source_kind: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(), onupdate=sa.func.now()
    )


class DramaEpisodeSlotBackfillState(Base):
    __tablename__ = "drama_episode_slot_backfill_state"
    __table_args__ = (
        sa.Index("ix_drama_slot_state_status", "status", "task_id"),
    )

    task_id: Mapped[int] = mapped_column(sa.Integer(), primary_key=True, autoincrement=False)
    status: Mapped[str] = mapped_column(sa.String(24), nullable=False, server_default="unmigrated")
    last_cursor_id: Mapped[int] = mapped_column(sa.Integer(), nullable=False, server_default="0")
    v1_rows_seen: Mapped[int] = mapped_column(sa.Integer(), nullable=False, server_default="0")
    v2_rows_written: Mapped[int] = mapped_column(sa.Integer(), nullable=False, server_default="0")
    conflict_count: Mapped[int] = mapped_column(sa.Integer(), nullable=False, server_default="0")
    schema_version: Mapped[int] = mapped_column(sa.Integer(), nullable=False, server_default="1")
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(), onupdate=sa.func.now()
    )


class DramaEpisodeSlotConflict(Base):
    __tablename__ = "drama_episode_slot_conflicts"
    __table_args__ = (
        sa.Index("ix_drama_slot_conflict_source", "task_id", "v1_row_id"),
        sa.Index("ix_drama_slot_conflict_pending", "task_id", "resolved"),
    )

    id: Mapped[int] = mapped_column(sa.Integer(), primary_key=True)
    task_id: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    conflict_code: Mapped[str] = mapped_column(sa.String(48), nullable=False)
    v1_row_id: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    account_id: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    fid: Mapped[str | None] = mapped_column(sa.String(128), nullable=True)
    detail_json: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    resolved: Mapped[bool] = mapped_column(sa.Boolean(), nullable=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(), onupdate=sa.func.now()
    )
