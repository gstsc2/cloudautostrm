"""Durable checkpoints for composite storage changes only."""

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class StorageMutationEnvelope(Base):
    __tablename__ = "storage_mutation_envelopes"
    __table_args__ = (
        sa.UniqueConstraint("operation_id", name="uq_storage_mutation_envelopes_op_id"),
        sa.Index("ix_storage_mutation_envelopes_state_updated", "state", "updated_at"),
    )

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    operation_id: Mapped[str] = mapped_column(sa.String(64))
    source_kind: Mapped[str] = mapped_column(sa.String(64))
    state: Mapped[str] = mapped_column(sa.String(32), default="pending")
    account_id: Mapped[int | None] = mapped_column(sa.Integer)
    target_account_id: Mapped[int | None] = mapped_column(sa.Integer)
    created_json: Mapped[str | None] = mapped_column(sa.Text)
    removed_json: Mapped[str | None] = mapped_column(sa.Text)
    retry_count: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    last_error: Mapped[str | None] = mapped_column(sa.String(2000).with_variant(sa.String(750), "mysql"))
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now())
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now(), onupdate=sa.func.now()
    )
