"""F-005 工作流跨进程数据库互斥锁表 `workflow_task_locks`（对齐 `monitor_organize_task_locks`）。"""

from __future__ import annotations

from sqlalchemy import Boolean, Float, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class WorkflowTaskLock(Base):
    """按工作流 ID 粒度的跨进程互斥锁与协同停止标记。"""

    __tablename__ = "workflow_task_locks"

    workflow_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("workflows.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    run_id: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0", index=True)
    owner: Mapped[str] = mapped_column(String(64), nullable=False)
    stop_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    locked_at_epoch: Mapped[float] = mapped_column(Float, nullable=False)
    expires_at_epoch: Mapped[float] = mapped_column(Float, nullable=False)


__all__ = ["WorkflowTaskLock"]
