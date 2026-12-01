"""R2-152: 永久删除类网盘软删除台账模型（`soft_delete_items`）。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Index, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class SoftDeleteItem(Base):
    """永久删除类驱动（如天翼云盘）软删除隔离记录：先 move 到 `/_回收/<YYYY-MM-DD>/...`，到期后再真删。"""

    __tablename__ = "soft_delete_items"
    __table_args__ = (
        Index("ix_soft_delete_account_purged", "account_id", "purged_at"),
        Index("ix_soft_delete_drive_purge_after", "drive_type", "purge_after"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False)
    account_name: Mapped[str] = mapped_column(String(128), nullable=False, server_default="")
    drive_type: Mapped[str] = mapped_column(String(32), nullable=False, server_default="")
    src_path: Mapped[str] = mapped_column(String(512), nullable=False, server_default="")
    dst_path: Mapped[str] = mapped_column(String(512), nullable=False, server_default="")
    fid: Mapped[str] = mapped_column(String(128), nullable=False, server_default="")
    size: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    is_dir: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    deleted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    deleted_by: Mapped[str] = mapped_column(String(128), nullable=False, server_default="")
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    restored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    purge_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


__all__ = ["SoftDeleteItem"]
