"""整理后处理链所需的持久化模型：外部媒体库目标 + 刷新/测试留痕。

说明：
- `ExternalMediaTarget` 是「自建外部媒体库」目标（Emby / Plex / 飞牛影视），用来替代
  现网未开源的那套刷库配置；一个目标 = 一个可刷新的媒体服务器（或其中的一个库）。
- `MediaRefreshLog` 记录每次「测试连接」与「刷新」的结果，trigger 只有 manual / post_process
  两种口径：手动（API 触发）与整理后处理（pipeline 自动触发）。
- token 是敏感字段：模型层原样保存，接口层统一脱敏成 `***`（见 app/api/routes/media_targets.py）。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.crypto import EncryptedText
from app.db.base import Base


# 媒体服务器类型：emby / plex / fnv（飞牛影视）
MEDIA_TARGET_KINDS = ("emby", "plex", "fnv")
# 刷新触发来源：manual（手动）/ post_process（整理后处理链）
MEDIA_REFRESH_TRIGGERS = ("manual", "post_process")


class ExternalMediaTarget(Base):
    """外部媒体库目标：一台 Emby / Plex / 飞牛影视，或其中的一个库。"""

    __tablename__ = "external_media_targets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # emby / plex / fnv
    kind: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    # 服务器地址（http(s)://host:port）
    url: Mapped[str] = mapped_column(Text, nullable=False)
    # 访问令牌（Emby: X-Emby-Token / Plex: X-Plex-Token / fnv: Authorization），落库透明加密，接口层脱敏
    token: Mapped[str | None] = mapped_column(EncryptedText("external_media_targets", "token"), nullable=True)
    # 飞牛影视完整协议凭据（用户名/密码/签名 secret/api_key），敏感字段落库透明加密、接口层脱敏
    username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    password: Mapped[str | None] = mapped_column(EncryptedText("external_media_targets", "password"), nullable=True)
    secret: Mapped[str | None] = mapped_column(EncryptedText("external_media_targets", "secret"), nullable=True)
    api_key: Mapped[str | None] = mapped_column(EncryptedText("external_media_targets", "api_key"), nullable=True)
    extra_config_json: Mapped[str | None] = mapped_column(EncryptedText("external_media_targets", "extra_config_json"), nullable=True)
    # Emby: 要刷新的 item id（支持逗号分隔多库，留空=整库）；Plex: 要刷新的目录；fnv: 媒体库 guid/名称
    library_id_or_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 可选路径前缀：把本地/网盘路径映射到媒体服务器视角的目录（Plex 常用于此）
    path_prefix: Mapped[str | None] = mapped_column(Text, nullable=True)

    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="1")

    last_test_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # 可空：还没测过时为 None，测过才有 True/False
    last_test_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    logs = relationship(
        "MediaRefreshLog",
        back_populates="target",
        lazy="selectin",
        cascade="all, delete-orphan",
    )


class MediaRefreshLog(Base):
    """一次「测试连接」或「刷新媒体库」的留痕。"""

    __tablename__ = "media_refresh_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    target_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("external_media_targets.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # 冗余一份 kind，目标被改名/改类型后历史记录仍然可读
    kind: Mapped[str] = mapped_column(String(16), nullable=False, server_default="")
    # manual / post_process
    trigger: Mapped[str] = mapped_column(String(16), nullable=False, server_default="manual", index=True)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    detail_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)

    target = relationship("ExternalMediaTarget", back_populates="logs")


__all__ = [
    "ExternalMediaTarget",
    "MediaRefreshLog",
    "MEDIA_TARGET_KINDS",
    "MEDIA_REFRESH_TRIGGERS",
]
