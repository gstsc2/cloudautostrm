"""302 播放遥测记录模型（`playback_records`），与 dl302 302 直链/反代联动。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class PlaybackRecord(Base):
    """单次 302 播放/直链解析的链路、会话、缓存命中与各阶段耗时记录。"""

    __tablename__ = "playback_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    method: Mapped[str | None] = mapped_column(String(16), nullable=True)
    bytes_sent: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    resolve_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    resolve_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    route: Mapped[str] = mapped_column(String(128), nullable=False, server_default="", index=True)
    proxy_mode: Mapped[str] = mapped_column(String(32), nullable=False, server_default="302", index=True)
    file_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)

    cache_hit: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0", index=True)
    seed_source_drive: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    seed_source_account: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status_code: Mapped[int] = mapped_column(Integer, nullable=False, server_default="302")

    # 各阶段耗时（毫秒）
    auth_ms: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    rate_limit_ms: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    resolve_ms: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    output_ms: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    stream_ms: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    match_ms: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    source_ms: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    restore_ms: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    link_ms: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    total_ms: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")

    error_stage: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    error_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)


__all__ = ["PlaybackRecord"]
