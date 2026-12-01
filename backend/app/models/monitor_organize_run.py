from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


# 运行状态：running / success / failed / partial / stopped
MONITOR_RUN_STATUSES = ("running", "success", "partial", "failed", "stopped")
# 计划明细动作：move（移动+改名）/ rename（仅改名）/ skip（跳过）/ none（待确认）
MONITOR_PLAN_ACTIONS = ("move", "rename", "skip", "none")
# 计划明细状态：planned / applied / skipped / failed / needs_confirm
MONITOR_PLAN_STATUSES = ("planned", "applied", "skipped", "failed", "needs_confirm")


class MonitorOrganizeRun(Base):
    """一次运行记录：扫描 + 识别 + 分类 + 命名 + （可选）执行，全部留痕。"""

    __tablename__ = "monitor_organize_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("monitor_organize_tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    source_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    # dry_run / apply
    mode: Mapped[str] = mapped_column(String(16), nullable=False, server_default="dry_run")
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="running", index=True)
    # manual / schedule / api
    trigger: Mapped[str] = mapped_column(String(16), nullable=False, server_default="manual")
    stats_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    log_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    task = relationship("MonitorOrganizeTask", back_populates="runs")
    items = relationship(
        "MonitorOrganizePlanItem",
        back_populates="run",
        lazy="selectin",
        cascade="all, delete-orphan",
    )


class MonitorOrganizePlanItem(Base):
    """计划明细：一行 = 一个文件的整理计划（dry-run 下就是给用户看的计划表）。"""

    __tablename__ = "monitor_organize_plan_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("monitor_organize_runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    file_record_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fid: Mapped[str] = mapped_column(String(128), nullable=False)
    origin_name: Mapped[str] = mapped_column(String(512), nullable=False)
    origin_path: Mapped[str] = mapped_column(Text, nullable=False)

    action: Mapped[str] = mapped_column(String(16), nullable=False, server_default="none")
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="planned", index=True)

    media_type: Mapped[str | None] = mapped_column(String(8), nullable=True)
    title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    season: Mapped[int | None] = mapped_column(Integer, nullable=True)
    episode: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tmdb_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    category: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 目标目录（网盘内绝对路径）与目标文件名
    target_dir: Mapped[str | None] = mapped_column(Text, nullable=True)
    target_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    identify_stage: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # 是否由人工覆盖锁定产生
    is_override: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    # 质量预检查标记：unmatched / ambiguous / mismatch / None
    quality_flag: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 识别/分类/命名过程的说明，便于排查为什么归到这一类
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    run = relationship("MonitorOrganizeRun", back_populates="items")


__all__ = [
    "MonitorOrganizeRun",
    "MonitorOrganizePlanItem",
    "MONITOR_RUN_STATUSES",
    "MONITOR_PLAN_ACTIONS",
    "MONITOR_PLAN_STATUSES",
]
