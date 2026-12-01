"""F-037 统一运行日志中心模型：`operation_logs` + `operation_log_entries`。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class OperationLog(Base):
    """全系统各模块统一运行日志主表（STRM/CAS/刮削/缓存/TMDB/通知/订阅/播放采集/工作流/备份/巡检）。"""

    __tablename__ = "operation_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    module: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    target_type: Mapped[str | None] = mapped_column(String(48), nullable=True)
    target_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    target_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    trigger: Mapped[str] = mapped_column(String(32), nullable=False, server_default="manual", index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="running", index=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    detail_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    entries = relationship(
        "OperationLogEntry",
        back_populates="operation_log",
        cascade="all, delete-orphan",
        order_by="OperationLogEntry.seq.asc()",
        lazy="selectin",
    )


class OperationLogEntry(Base):
    """单次运行日志的分步明细行。"""

    __tablename__ = "operation_log_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    log_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("operation_logs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    level: Mapped[str] = mapped_column(String(16), nullable=False, server_default="INFO")
    stage: Mapped[str | None] = mapped_column(String(64), nullable=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    operation_log = relationship("OperationLog", back_populates="entries")


__all__ = ["OperationLog", "OperationLogEntry"]
