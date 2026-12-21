"""跨进程网盘 Token 刷新锁模型（`drive_account_token_locks`）。"""

from __future__ import annotations

from sqlalchemy import ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedText
from app.db.base import Base, EPOCH_SECONDS


class DriveAccountTokenLock(Base):
    """防止多进程/多线程并发刷新同一网盘账号 OAuth/Refresh Token 造成竞态覆盖。"""

    __tablename__ = "drive_account_token_locks"

    account_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("drive_accounts.id", ondelete="CASCADE"),
        primary_key=True,
    )
    owner: Mapped[str] = mapped_column(String(128), nullable=False)
    refresh_token: Mapped[str | None] = mapped_column(
        EncryptedText("drive_account_token_locks", "refresh_token"),
        nullable=True,
    )
    locked_at_epoch: Mapped[float] = mapped_column(EPOCH_SECONDS, nullable=False, server_default="0")
    expires_at_epoch: Mapped[float] = mapped_column(EPOCH_SECONDS, nullable=False, server_default="0")


__all__ = ["DriveAccountTokenLock"]
