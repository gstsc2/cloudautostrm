from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class MonitorSource(Base):
    """监控源：一个网盘账号下的某个目录。

    一个监控源负责“看住”一个云盘目录（可递归），按 poll_seconds 周期性扫描，
    扫到的视频文件写进 MonitorFileRecord 做指纹比对。
    """

    __tablename__ = "monitor_sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # 源类型：account（网盘账号目录，默认）/ local（容器内本地目录）
    source_type: Mapped[str] = mapped_column(String(16), nullable=False, server_default="account")
    # 网盘账号名：对应 drive_accounts 里的账户名，取适配器时用它（local 源留空）
    account_name: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    # 监控目录：account 时是网盘内绝对路径（如 /我的云盘/待整理）；
    # local 时是容器内本地绝对路径（如 /media/待整理）
    dir_path: Mapped[str] = mapped_column(Text, nullable=False)
    # 是否递归扫描子目录
    recursive: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="1")
    # 轮询间隔（秒），调度器按它注册定时任务
    poll_seconds: Mapped[int] = mapped_column(Integer, nullable=False, server_default="600")
    # v2.48.0: 监控策略模式（auto 按网盘择优 / life_event / local_watch / mtime_prune / fast_listall / recent_poll / full_poll）
    monitor_mode: Mapped[str] = mapped_column(String(32), nullable=False, server_default="auto")
    # F-061: 停稳扫描次数门槛（0=立即入计划，离线磁力目录默认 2）
    settle_scans: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # 只扫这些扩展名（逗号分隔）；留空用内置视频扩展名白名单
    video_exts: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # 文件名包含这些关键词则跳过（逗号分隔，不区分大小写），用于过滤样本/广告文件
    exclude_keywords: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="1")

    last_scan_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # 上次扫描结果摘要（JSON 文本），便于前端直接展示
    last_scan_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    files = relationship(
        "MonitorFileRecord",
        back_populates="source",
        lazy="selectin",
        cascade="all, delete-orphan",
    )
    tasks = relationship(
        "MonitorOrganizeTask",
        back_populates="source",
        lazy="selectin",
        cascade="all, delete-orphan",
    )


__all__ = ["MonitorSource"]
