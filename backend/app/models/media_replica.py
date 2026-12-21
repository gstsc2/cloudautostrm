from __future__ import annotations

from datetime import datetime
import hashlib

from sqlalchemy import BigInteger, DateTime, Index, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, validates

from app.db.base import Base


REPLICA_ROLES: tuple[str, ...] = ("cas_backup", "sub_player")
REPLICA_MATERIALIZED_VIA: tuple[str, ...] = ("rapid_upload", "family_cloud", "share_save", "manual_mirror")
REPLICA_STATES: tuple[str, ...] = ("active", "stale", "orphaned", "evicting", "deleted")


def normalize_replica_rel_path(rel_path: str | None) -> str:
    clean = str(rel_path or "").strip().replace("\\", "/").strip("/")
    while "//" in clean:
        clean = clean.replace("//", "/")
    return clean


def compute_origin_path_hash(origin_rel_path: str | None) -> str:
    norm = normalize_replica_rel_path(origin_rel_path)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


class MediaReplica(Base):
    __tablename__ = "media_replicas"
    __table_args__ = (
        UniqueConstraint(
            "origin_account_id",
            "replica_account_id",
            "origin_path_hash",
            "replica_role",
            name="uq_media_replicas_origin_target_path_role",
        ),
        Index("ix_media_replicas_playback_fid", "replica_account_id", "replica_fid"),
        Index(
            "ix_media_replicas_sub_lru",
            "replica_account_id",
            "replica_role",
            "state",
            "last_accessed_at",
        ),
        Index(
            "ix_media_replicas_origin_state",
            "origin_account_id",
            "origin_path_hash",
            "state",
        ),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    origin_account_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    origin_drive_type: Mapped[str] = mapped_column(String(64), nullable=False)
    origin_rel_path: Mapped[str] = mapped_column(
        String(2048).with_variant(String(750), "mysql"),
        nullable=False,
    )
    origin_path_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    replica_account_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    replica_drive_type: Mapped[str] = mapped_column(String(64), nullable=False)
    replica_role: Mapped[str] = mapped_column(String(24), nullable=False, server_default="cas_backup")
    materialized_via: Mapped[str] = mapped_column(String(32), nullable=False, server_default="rapid_upload")
    replica_fid: Mapped[str] = mapped_column(String(128), nullable=False)
    replica_pick_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    replica_path: Mapped[str] = mapped_column(
        String(2048).with_variant(String(750), "mysql"),
        nullable=False,
    )
    file_size: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    source_fid: Mapped[str | None] = mapped_column(String(128))
    source_version: Mapped[str | None] = mapped_column(String(128))
    content_hash: Mapped[str | None] = mapped_column(String(128))
    pinned_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    content_sha1: Mapped[str | None] = mapped_column(String(40), nullable=True)
    content_md5: Mapped[str | None] = mapped_column(String(32), nullable=True)
    content_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    state: Mapped[str] = mapped_column(String(24), nullable=False, server_default="active")
    last_accessed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    @validates("replica_fid")
    def _validate_replica_fid(self, _key: str, value: str) -> str:
        cleaned = str(value or "").strip()
        if not cleaned:
            raise ValueError("replica_fid 不能为空")
        return cleaned


__all__ = [
    "MediaReplica",
    "REPLICA_MATERIALIZED_VIA",
    "REPLICA_ROLES",
    "REPLICA_STATES",
    "compute_origin_path_hash",
    "normalize_replica_rel_path",
]
