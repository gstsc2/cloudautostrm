from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


# 文件状态机：pending（扫描到，待识别）→ identified（已识别）→ planned（已出计划）
# → applied（已入库）/ skipped（跳过）/ failed（失败）
MONITOR_FILE_STATUSES = (
    "pending",
    "identified",
    "needs_confirm",
    "planned",
    "applied",
    "skipped",
    "failed",
)


class MonitorFileRecord(Base):
    """文件指纹记录：以 (source_id, fid) 为唯一键，靠 size + updated_at 判断“有变化”。"""

    __tablename__ = "monitor_file_records"
    __table_args__ = (
        UniqueConstraint("source_id", "fid", name="uq_monitor_file_records_source_fid"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("monitor_sources.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    fid: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(512), nullable=False)
    # 相对监控根目录的路径（不含文件名，包含文件名时看 rel_path）
    rel_path: Mapped[str] = mapped_column(Text, nullable=False)
    parent_rel: Mapped[str] = mapped_column(String(1024), nullable=False, server_default="")
    size: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    # 网盘返回的更新时间原样保存（不同网盘字段不一致，只用于比对，不参与解析）
    updated_at_raw: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 指纹：size + updated_at_raw 拼在一起，值变了就说明文件被替换/重传
    fingerprint: Mapped[str] = mapped_column(String(160), nullable=False, server_default="")
    # F-061: 连续指纹未变化次数（用于离线磁力下载停稳判定）
    stable_scans: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending", index=True)

    # 识别结果缓存（JSON），避免每次都重跑识别
    identified_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 最近一次计划结果（JSON：目标目录/目标文件名/分类等）
    plan_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    dest_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    scanned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    source = relationship("MonitorSource", back_populates="files")


__all__ = ["MonitorFileRecord", "MONITOR_FILE_STATUSES"]
