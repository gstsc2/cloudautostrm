from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Index, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class PluginDefinition(Base):
    __tablename__ = "plugin_definitions"
    __table_args__ = (Index("uq_plugin_definitions_module_name", "module_name", unique=True),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    plugin_key: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    module_name: Mapped[str] = mapped_column(String(128), nullable=False)
    source_type: Mapped[str] = mapped_column(String(16), nullable=False)
    version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    installed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="1")
    discovered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    config = relationship("PluginConfig", back_populates="definition", uselist=False, lazy="selectin")
