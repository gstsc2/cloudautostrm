from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String, Text, event, func
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import decrypt_secret, encrypt_secret, should_encrypt_drive_credentials
from app.db.base import Base


class DriveAccount(Base):
    __tablename__ = "drive_accounts"
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    drive_type: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    # 底层列保留原列名 cookie / config_json；通过 hybrid_property + before_insert/before_update
    # 实现非 dl302 网盘默认 Fernet 加密（或 DRIVE_CREDENTIALS_ENCRYPT_ALL=1 全网盘加密），读时透明解密兼容旧明文。
    _cookie_stored: Mapped[str] = mapped_column("cookie", Text, nullable=False)
    _config_json_stored: Mapped[str | None] = mapped_column("config_json", Text, nullable=True)
    credential_epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    profile_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="1")
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    priority: Mapped[int] = mapped_column(Integer, nullable=False, server_default="100")
    capacity_warning_threshold: Mapped[int] = mapped_column(Integer, nullable=False, server_default="85")
    runtime_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    probe_fail_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    def bump_credential_epoch(self) -> None:
        """Explicit credential and lifecycle changes only, never adapter writeback."""
        self.credential_epoch = int(self.credential_epoch or 0) + 1

    @hybrid_property
    def cookie(self) -> str:
        return (
            decrypt_secret(
                self._cookie_stored,
                table="drive_accounts",
                field="cookie",
                row_id=self.id,
                label=self.name or "",
            )
            or ""
        )

    @cookie.setter
    def cookie(self, value: str | None) -> None:
        raw = "" if value is None else str(value)
        if should_encrypt_drive_credentials(self.drive_type):
            self._cookie_stored = encrypt_secret(raw) or ""
        else:
            self._cookie_stored = raw

    @cookie.expression
    def cookie(cls):
        return cls._cookie_stored

    @hybrid_property
    def config_json(self) -> str | None:
        return decrypt_secret(
            self._config_json_stored,
            table="drive_accounts",
            field="config_json",
            row_id=self.id,
            label=self.name or "",
        )

    @config_json.setter
    def config_json(self, value: str | None) -> None:
        if value is None:
            self._config_json_stored = None
            return
        raw = str(value)
        if should_encrypt_drive_credentials(self.drive_type):
            self._config_json_stored = encrypt_secret(raw)
        else:
            self._config_json_stored = raw

    @config_json.expression
    def config_json(cls):
        return cls._config_json_stored


def _apply_drive_account_encryption(_mapper, _connection, target: DriveAccount) -> None:
    """兜底处理 kwargs 赋参顺序（例如先设 cookie 后设 drive_type），确保写库前按规则落密文。"""
    if not should_encrypt_drive_credentials(target.drive_type):
        return
    if target._cookie_stored:
        target._cookie_stored = encrypt_secret(target._cookie_stored) or ""
    if target._config_json_stored:
        target._config_json_stored = encrypt_secret(target._config_json_stored)


event.listen(DriveAccount, "before_insert", _apply_drive_account_encryption)
event.listen(DriveAccount, "before_update", _apply_drive_account_encryption)
