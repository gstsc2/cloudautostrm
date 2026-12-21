from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class EdgeGatewayNode(Base):
    __tablename__ = "edge_gateway_nodes"
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    node_id: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    secret_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    scope: Mapped[str] = mapped_column(String(32), nullable=False, server_default="redirect_only")
    invalidate_webhook_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    allowed_cidrs: Mapped[str | None] = mapped_column(String(512), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="1")
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # edge-v1.1: 节点治理、管理台跳转、心跳遥测、Webhook 回执与双密钥宽限期字段
    group_name: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    admin_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    allowed_drives: Mapped[str | None] = mapped_column(String(256), nullable=True)
    max_resolve_qps: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    max_proxy_mbps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_proxy_streams: Mapped[int | None] = mapped_column(Integer, nullable=True)
    proxy_policy_revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    prev_secret_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    prev_secret_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_heartbeat_meta_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_webhook_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_webhook_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    last_webhook_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_webhook_error: Mapped[str | None] = mapped_column(String(256), nullable=True)
    consecutive_webhook_failures: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    offline_alerted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
