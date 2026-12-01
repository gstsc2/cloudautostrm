"""F-064a / F-064b / F-064c: 关键词订阅、RSS/Atom 订阅与 TMDB 榜单/列表订阅数据模型。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class KeywordSubscription(Base):
    __tablename__ = "keyword_subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    keywords_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    match_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="any", server_default="any")
    exclude_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    drive_types_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    min_size_gb: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default="0")
    max_size_gb: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default="0")
    quality_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    interval_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=120, server_default="120")
    top_n: Mapped[int] = mapped_column(Integer, nullable=False, default=5, server_default="5")
    auto_create_task: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    task_defaults_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_matches_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())


class RssSubscription(Base):
    __tablename__ = "rss_subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    feed_url: Mapped[str] = mapped_column(String(512), nullable=False)
    include_regex: Mapped[str | None] = mapped_column(String(512), nullable=True)
    exclude_regex: Mapped[str | None] = mapped_column(String(512), nullable=True)
    title_template: Mapped[str | None] = mapped_column(String(512), nullable=True)
    interval_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=60, server_default="60")
    auto_create_task: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    task_defaults_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_fetched_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    etag: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_modified: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())


class RssItem(Base):
    __tablename__ = "rss_items"
    __table_args__ = (UniqueConstraint("subscription_id", "guid", name="uq_rss_item_sub_guid"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    subscription_id: Mapped[int] = mapped_column(Integer, ForeignKey("rss_subscriptions.id", ondelete="CASCADE"), nullable=False, index=True)
    guid: Mapped[str] = mapped_column(String(255), nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    link: Mapped[str | None] = mapped_column(String(512), nullable=True)
    published_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    matched_tmdb_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    task_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="discovered", server_default="discovered")
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())


class TmdbSubscription(Base):
    __tablename__ = "tmdb_subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="discover", server_default="discover")
    media_type: Mapped[str] = mapped_column(String(16), nullable=False, default="tv", server_default="tv")
    params_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    sort_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    min_vote: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default="0")
    min_vote_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    year_from: Mapped[int | None] = mapped_column(Integer, nullable=True)
    year_to: Mapped[int | None] = mapped_column(Integer, nullable=True)
    top_n: Mapped[int] = mapped_column(Integer, nullable=False, default=10, server_default="10")
    interval_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=360, server_default="360")
    auto_create_task: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    task_defaults_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_items_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())
