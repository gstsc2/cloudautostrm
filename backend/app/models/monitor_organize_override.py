"""整理任务的人工覆盖锁定表：保存用户在看板上手动修正的 TMDB / 标题 / 季 / 集 / 分类 / 跳过决策。

约定：
- 以 `(task_id, fid)` 为唯一键；同一文件多次手动调整直接原地更新；
- `locked=True` 时，下次重新 `plan` / `apply` 沿用人工覆盖，不被自动识别抹掉；
- `skip=True` 时，等价于从计划移除该文件（标记 skipped，不执行搬移/改名）。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class MonitorOrganizeOverride(Base):
    """单文件级人工覆盖与锁定记录。"""

    __tablename__ = "monitor_organize_overrides"
    __table_args__ = (
        UniqueConstraint("task_id", "fid", name="uq_monitor_organize_overrides_task_fid"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("monitor_organize_tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    file_record_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("monitor_file_records.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    fid: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    origin_name: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # 人工指定的识别字段（None 表示沿用自动识别结果）
    media_type: Mapped[str | None] = mapped_column(String(8), nullable=True)
    title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    season: Mapped[int | None] = mapped_column(Integer, nullable=True)
    episode: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tmdb_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    category: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # skip=True：人工移出计划/跳过；locked=True：下次 plan 保持人工结果
    skip: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    locked: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="1")
    note: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    task = relationship("MonitorOrganizeTask", back_populates="overrides")


__all__ = ["MonitorOrganizeOverride"]
