"""F-046: AI/TMDB 识别缓存表（`identify_cache`）。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Float, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class IdentifyCache(Base):
    """缓存 TMDB 阶段命中结果，降低同一作品重复扫描的外部检索次数。"""

    __tablename__ = "identify_cache"
    __table_args__ = (UniqueConstraint("cache_key", name="uq_identify_cache_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cache_key: Mapped[str] = mapped_column(String(64), nullable=False)
    media_type: Mapped[str] = mapped_column(String(16), nullable=False, server_default="")
    title: Mapped[str] = mapped_column(String(255), nullable=False, server_default="")
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tmdb_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    season: Mapped[int | None] = mapped_column(Integer, nullable=True)
    stage: Mapped[str] = mapped_column(String(32), nullable=False, server_default="tmdb")
    confidence: Mapped[float] = mapped_column(Float, nullable=False, server_default="0")
    payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    hits: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
        index=True,
    )


__all__ = ["IdentifyCache"]
