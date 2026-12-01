"""外部订阅请求通道模型（`subreq_requests` / `subreq_channel_states`）：求片提交、自动/人工审批与通道配置。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedText
from app.db.base import Base

SUBREQ_STATUSES = ("pending", "approved", "rejected", "fulfilled")


class SubreqRequest(Base):
    """单条求片 / 订阅请求记录。"""

    __tablename__ = "subreq_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel: Mapped[str] = mapped_column(String(64), nullable=False, server_default="web", index=True)
    external_user_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    external_username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    chat_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reply_token: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reply_token_expire_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    media_source: Mapped[str] = mapped_column(String(32), nullable=False, server_default="tmdb")
    media_type: Mapped[str] = mapped_column(String(16), nullable=False, server_default="movie")
    tmdb_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    season: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # pending / approved / rejected / fulfilled
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="pending", index=True)
    auto_approved: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    requested_account: Mapped[str | None] = mapped_column(String(128), nullable=True)
    workflow_ids_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_by_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    linked_task_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class SubreqChannelState(Base):
    """订阅请求通道状态与审批策略（telegram / webhook / emby / web）。"""

    __tablename__ = "subreq_channel_states"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="1")
    auto_approve: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    default_account: Mapped[str | None] = mapped_column(String(128), nullable=True)
    config_json: Mapped[str | None] = mapped_column(EncryptedText("subreq_channel_states", "config_json"), nullable=True)
    last_active_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


__all__ = ["SubreqChannelState", "SubreqRequest", "SUBREQ_STATUSES"]
