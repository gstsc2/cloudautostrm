"""v2.66.0: STRM 增量清单持久化表（替代 60-150MB 全量 JSON 重写，双库 O(Δ) 主键读写）。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class StrmManifestEntry(Base):
    __tablename__ = "strm_manifest_entries"
    __table_args__ = (
        UniqueConstraint("root_key", "mode", "rel_path_hash", name="uq_strm_manifest_root_mode_relhash"),
        Index("ix_strm_manifest_root_mode_acc", "root_key", "mode", "account_id"),
        Index("ix_strm_manifest_root_mode_updated", "root_key", "mode", "updated_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    root_key: Mapped[str] = mapped_column(String(128), nullable=False)
    mode: Mapped[str] = mapped_column(String(32), nullable=False)
    rel_path_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # 严格不建索引，并按 MySQL 8.0 750 字符变体对齐 lsdir_cache.full_path 防 Error 1406
    rel_path: Mapped[str] = mapped_column(String(2048).with_variant(String(750), "mysql"), nullable=False)
    rel_path_overflow: Mapped[str | None] = mapped_column(Text, nullable=True)
    url_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


__all__ = ["StrmManifestEntry"]
