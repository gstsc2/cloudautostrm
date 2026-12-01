"""F-060: STRM 全量/增量同步状态表。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class StrmSyncState(Base):
    __tablename__ = "strm_sync_state"
    __table_args__ = (
        UniqueConstraint("account_id", "root_dir", name="uq_strm_sync_state_acc_root"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    root_dir: Mapped[str] = mapped_column(String(255), nullable=False)
    last_full_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_incremental_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_mode: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_result_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


__all__ = ["StrmSyncState"]
