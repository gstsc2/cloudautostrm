"""监控整理跨进程任务锁模型（`monitor_organize_task_locks`）。"""

from __future__ import annotations

from sqlalchemy import Boolean, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, EPOCH_SECONDS


class MonitorOrganizeTaskLock(Base):
    """按整理任务粒度的数据库级互斥锁与跨进程协同停止标记。"""

    __tablename__ = "monitor_organize_task_locks"

    task_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("monitor_organize_tasks.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    run_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    owner: Mapped[str] = mapped_column(String(64), nullable=False)
    stop_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    locked_at_epoch: Mapped[float] = mapped_column(EPOCH_SECONDS, nullable=False)
    expires_at_epoch: Mapped[float] = mapped_column(EPOCH_SECONDS, nullable=False)


__all__ = ["MonitorOrganizeTaskLock"]
