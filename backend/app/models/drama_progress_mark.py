"""Last verified progress, anchor and retirement evidence for one task."""
from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class DramaProgressMark(Base):
    __tablename__ = "drama_progress_marks"

    task_id: Mapped[int] = mapped_column(sa.Integer(), primary_key=True, autoincrement=False)
    task_uid: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    scope_hash: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    binding_version: Mapped[int] = mapped_column(sa.BigInteger(), nullable=False)
    anchor_fid_hash: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    anchor_season: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    anchor_episode: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    anchor_state: Mapped[str] = mapped_column(sa.String(24), nullable=False)
    snapshot_epoch: Mapped[int] = mapped_column(sa.BigInteger(), nullable=False)
    retire_epoch: Mapped[int] = mapped_column(sa.BigInteger(), nullable=False)
    evidence_state: Mapped[str] = mapped_column(sa.String(24), nullable=False)
    last_good_json: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    retired_pairs_json: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
