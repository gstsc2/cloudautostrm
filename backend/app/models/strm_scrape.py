"""独立 STRM 库 NFO 刮削器索引模型（`strm_scrape_items`）。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

STRM_SCRAPE_STATUSES = ("pending", "scraped", "failed", "doubt")


class StrmScrapeItem(Base):
    """本地 STRM 目录中的一个 .strm 条目及其刮削状态。"""

    __tablename__ = "strm_scrape_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # 相对 StrmRootDir 的正斜杠路径（唯一键，512 兼容 MySQL utf8mb4 索引长度上限）
    rel_path: Mapped[str] = mapped_column(String(512), nullable=False, unique=True)
    # v2.42.0: 关联云盘源文件 fid（文件改名/移动重建 .strm 时按 source_fid 保留手工锁定与 TMDB 绑定）
    source_fid: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    file_name: Mapped[str] = mapped_column(String(512), nullable=False)
    dir_rel: Mapped[str] = mapped_column(String(512), nullable=False, server_default="", index=True)

    media_type: Mapped[str | None] = mapped_column(String(16), nullable=True, index=True)
    title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    season: Mapped[int | None] = mapped_column(Integer, nullable=True)
    episode: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tmdb_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    poster_path: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # pending / scraped / failed / doubt
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending", index=True)
    # locked=True 时全量刮削保留手工匹配的 tmdb_id/季/集
    locked: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    has_nfo: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    has_poster: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    scraped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


__all__ = ["StrmScrapeItem", "STRM_SCRAPE_STATUSES"]
