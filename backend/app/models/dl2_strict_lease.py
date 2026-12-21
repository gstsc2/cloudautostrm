from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


STRICT_LEASE_STATES: tuple[str, ...] = ("reserved", "active", "released", "expired")


class Dl2StrictLease(Base):
    """v3.3.0 Stage 2 (INV-330-01): 双库持久化严格 302 租约表（4 时间戳两阶段预留/按最终履约提交，禁止盲踢活跃播放）。"""

    __tablename__ = "dl2_strict_leases"
    __table_args__ = (
        UniqueConstraint(
            "account_id",
            "viewer_key",
            name="uq_dl2_strict_leases_acc_viewer",
        ),
        Index(
            "ix_dl2_strict_leases_acc_hold",
            "account_id",
            "state",
            "lease_hold_until",
        ),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    drive_key: Mapped[str] = mapped_column(String(32), nullable=False)
    viewer_key: Mapped[str] = mapped_column(String(128), nullable=False)
    client_ip: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    device_id: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    path_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    state: Mapped[str] = mapped_column(String(24), nullable=False, default="reserved")

    # 4 个显式分离生命周期时间戳（Codex L7 裁决 #1）
    cache_valid_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    upstream_valid_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    lease_hold_until: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    replica_protect_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())
