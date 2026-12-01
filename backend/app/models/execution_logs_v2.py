"""执行日志拆表 v2 模型：`task_execution_files`、`task_execution_log_entries`、`sync_execution_log_entries`。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class TaskExecutionFile(Base):
    """单次追剧/转存任务执行的文件级结构化明细。"""

    __tablename__ = "task_execution_files"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    execution_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("task_executions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    task_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    origin_name: Mapped[str] = mapped_column(String(512), nullable=False)
    target_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    saved_fid: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    relative_dir: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    file_size: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    # transferred / skipped / failed
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="transferred", index=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class TaskExecutionLogEntry(Base):
    """追剧/转存任务的结构化执行日志条目（v2 拆表）。"""

    __tablename__ = "task_execution_log_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    execution_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("task_executions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, server_default="log")
    level: Mapped[str] = mapped_column(String(16), nullable=False, server_default="INFO", index=True)
    stage: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    data_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class SyncExecutionLogEntry(Base):
    """同步任务的结构化执行日志条目（v2 拆表）。"""

    __tablename__ = "sync_execution_log_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    sync_execution_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("sync_executions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, server_default="log")
    level: Mapped[str] = mapped_column(String(16), nullable=False, server_default="INFO", index=True)
    stage: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    data_json: Mapped[str | None] = mapped_column(Text, nullable=True)


__all__ = ["SyncExecutionLogEntry", "TaskExecutionFile", "TaskExecutionLogEntry"]
