from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class CategoryRule(Base):
    """分类规则：按 media_type 分组、按 sort_order 顺序匹配，第一个命中的规则胜出。

    match_json 语义（见 PLAN §2.2）：
      {"genre_ids": [16], "original_language": ["zh"], "origin_country": ["CN"]}
    三个键都是可选的“命中条件”，彼此是「与」关系；列表内部是「或」关系。
    match_json 为空对象/空值表示兜底规则（该 media_type 的最后一个应该就是兜底）。
    """

    __tablename__ = "category_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # movie / tv
    media_type: Mapped[str] = mapped_column(String(8), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    # 分类目录名（相对整理任务的 target_root）
    target: Mapped[str] = mapped_column(Text, nullable=False)
    match_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


__all__ = ["CategoryRule"]
