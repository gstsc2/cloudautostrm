"""Ingest provenance and physical file identities."""

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

_PATH = sa.String(2048).with_variant(sa.String(750), "mysql")


class MediaIngestLineage(Base):
    __tablename__ = "media_ingest_lineage"
    __table_args__ = (
        sa.UniqueConstraint("lineage_key_hash", name="uq_media_ingest_lineage_key"),
        sa.Index("ix_media_lineage_acc_fid", "account_id", "fid"),
        sa.Index("ix_media_lineage_tmdb", "tmdb_id", "season", "episode"),
        sa.Index("ix_media_lineage_source_ref", "source_ref_hash"),
        sa.Index("ix_media_lineage_status_updated", "status", "updated_at"),
    )

    id: Mapped[int] = mapped_column(sa.Integer(), primary_key=True)
    lineage_key_hash: Mapped[str] = mapped_column(sa.String(64))
    account_id: Mapped[int] = mapped_column(sa.Integer())
    drive_type: Mapped[str] = mapped_column(sa.String(32), server_default="")
    fid: Mapped[str] = mapped_column(sa.String(128), server_default="")
    source_kind: Mapped[str] = mapped_column(sa.String(32), server_default="unknown")
    source_ref_hash: Mapped[str | None] = mapped_column(sa.String(64))
    source_ref_display: Mapped[str | None] = mapped_column(sa.String(255))
    source_task_id: Mapped[int | None] = mapped_column(sa.Integer())
    origin_path: Mapped[str | None] = mapped_column(_PATH)
    target_path: Mapped[str | None] = mapped_column(_PATH)
    strm_rel_path: Mapped[str | None] = mapped_column(_PATH)
    file_size: Mapped[int] = mapped_column(sa.BigInteger(), server_default="0")
    content_hash_algo: Mapped[str | None] = mapped_column(sa.String(32))
    content_hash: Mapped[str | None] = mapped_column(sa.String(128))
    tmdb_id: Mapped[str | None] = mapped_column(sa.String(64))
    media_type: Mapped[str | None] = mapped_column(sa.String(16))
    season: Mapped[int | None] = mapped_column(sa.Integer())
    episode: Mapped[int | None] = mapped_column(sa.Integer())
    identify_layer: Mapped[str | None] = mapped_column(sa.String(8))
    identify_confidence: Mapped[float] = mapped_column(sa.Float(), server_default="0")
    status: Mapped[str] = mapped_column(sa.String(16), server_default="active")
    revoked_reason: Mapped[str | None] = mapped_column(sa.String(255))
    revoked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now())
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now(), onupdate=sa.func.now())


class MediaHashFingerprint(Base):
    __tablename__ = "media_hash_fingerprints"
    __table_args__ = (
        sa.UniqueConstraint("fingerprint_hash", name="uq_media_hash_fingerprints_fp"),
        sa.Index("ix_media_fp_tmdb", "tmdb_id"),
        sa.Index("ix_media_fp_status", "status"),
    )

    id: Mapped[int] = mapped_column(sa.Integer(), primary_key=True)
    fingerprint_hash: Mapped[str] = mapped_column(sa.String(64))
    hash_algo: Mapped[str] = mapped_column(sa.String(32))
    hash_value: Mapped[str] = mapped_column(sa.String(128))
    file_size: Mapped[int] = mapped_column(sa.BigInteger())
    tmdb_id: Mapped[str | None] = mapped_column(sa.String(64))
    media_type: Mapped[str | None] = mapped_column(sa.String(16))
    season: Mapped[int | None] = mapped_column(sa.Integer())
    episode: Mapped[int | None] = mapped_column(sa.Integer())
    title: Mapped[str | None] = mapped_column(sa.String(255))
    trust_layer: Mapped[str] = mapped_column(sa.String(8), server_default="L5")
    hit_count: Mapped[int] = mapped_column(sa.Integer(), server_default="0")
    conflict_count: Mapped[int] = mapped_column(sa.Integer(), server_default="0")
    status: Mapped[str] = mapped_column(sa.String(16), server_default="active")
    source_lineage_id: Mapped[int | None] = mapped_column(sa.Integer())
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now())
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now(), onupdate=sa.func.now())
