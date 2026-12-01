"""HDHive 资源站账号管理模型（`hdhive_accounts`）。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedText
from app.db.base import Base


class HDHiveAccount(Base):
    """HDHive 站点账号（支持签到与积分自动解锁上限控制）。"""

    __tablename__ = "hdhive_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    base_url: Mapped[str] = mapped_column(String(512), nullable=False, server_default="https://hdhive.org")
    client_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    app_secret: Mapped[str | None] = mapped_column(EncryptedText("hdhive_accounts", "app_secret"), nullable=True)
    access_token: Mapped[str | None] = mapped_column(EncryptedText("hdhive_accounts", "access_token"), nullable=True)
    refresh_token: Mapped[str | None] = mapped_column(EncryptedText("hdhive_accounts", "refresh_token"), nullable=True)
    role: Mapped[str] = mapped_column(String(32), nullable=False, server_default="member")
    points: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    auto_unlock_max_points: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    checkin_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="1")
    checkin_is_gambler: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="1")

    last_checkin_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_checkin_result: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


__all__ = ["HDHiveAccount"]
