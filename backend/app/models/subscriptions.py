"""多源自动订阅模型：豆瓣榜单订阅（`douban_subscriptions` / `douban_subscription_items`）与 MoviePilot 订阅对接（`moviepilot_subscriptions`）。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class DoubanSubscription(Base):
    """豆瓣榜单自动订阅配置。"""

    __tablename__ = "douban_subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    main_category: Mapped[str] = mapped_column(String(64), nullable=False)
    sub_category: Mapped[str] = mapped_column(String(64), nullable=False)
    top_n: Mapped[int] = mapped_column(Integer, nullable=False, server_default="20")
    min_rating: Mapped[float] = mapped_column(Float, nullable=False, server_default="0")
    target_account_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    savepath: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="1")
    auto_create_task: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    workflow_ids_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    items = relationship(
        "DoubanSubscriptionItem",
        back_populates="subscription",
        lazy="selectin",
        cascade="all, delete-orphan",
    )


class DoubanSubscriptionItem(Base):
    """豆瓣订阅抓到的单部影视条目。"""

    __tablename__ = "douban_subscription_items"
    __table_args__ = (
        UniqueConstraint("subscription_id", "douban_id", name="uq_douban_sub_items_sub_douban"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    subscription_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("douban_subscriptions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    douban_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rating: Mapped[float | None] = mapped_column(Float, nullable=True)
    media_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    tmdb_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    poster_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # discovered / matched / task_created / skipped / failed
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="discovered", index=True)
    linked_task_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    subscription = relationship("DoubanSubscription", back_populates="items")


class MoviePilotSubscription(Base):
    """MoviePilot 订阅对接记录。"""

    __tablename__ = "moviepilot_subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mp_sub_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    media_type: Mapped[str] = mapped_column(String(16), nullable=False, server_default="tv")
    tmdb_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    season: Mapped[int | None] = mapped_column(Integer, nullable=True)
    quality_profile_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    filter_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # active / completed / paused / failed
    state: Mapped[str] = mapped_column(String(32), nullable=False, server_default="active", index=True)
    target_account_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    savepath: Mapped[str | None] = mapped_column(Text, nullable=True)
    linked_task_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


__all__ = ["DoubanSubscription", "DoubanSubscriptionItem", "MoviePilotSubscription"]
