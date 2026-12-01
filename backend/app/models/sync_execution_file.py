from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class SyncExecutionFile(Base):
    __tablename__ = "sync_execution_files"
    __table_args__ = (
        UniqueConstraint("sync_execution_id", "path", name="uq_sync_execution_files_execution_path"),
        Index("ix_sync_execution_files_execution_id", "sync_execution_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sync_execution_id: Mapped[int] = mapped_column(Integer, ForeignKey("sync_executions.id", ondelete="CASCADE"), nullable=False)
    path: Mapped[str] = mapped_column(Text().with_variant(String(740), "mysql"), nullable=False)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

