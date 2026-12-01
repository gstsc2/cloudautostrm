"""TMDB 按关键词搜索结果缓存表（`tmdb_search_cache`）。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class TMDBSearchCache(Base):
    """按 (language, media_type, query, year) 缓存 TMDB 搜索结果，降低重复打 API 频率。"""

    __tablename__ = "tmdb_search_cache"
    __table_args__ = (
        UniqueConstraint("language", "media_type", "query", "year", name="uq_tmdb_search_cache_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    language: Mapped[str] = mapped_column(String(16), nullable=False, server_default="zh-CN")
    media_type: Mapped[str] = mapped_column(String(16), nullable=False, server_default="multi")
    query: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    year: Mapped[str] = mapped_column(String(16), nullable=False, server_default="")
    results_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    hit_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)


__all__ = ["TMDBSearchCache"]
