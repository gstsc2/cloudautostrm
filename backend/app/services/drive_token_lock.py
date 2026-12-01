"""跨进程网盘 Token 刷新锁服务（`drive_account_token_locks`）。

用于多进程/多线程并发刷新同一网盘账号 OAuth/Refresh Token 时做互斥与超时抢占：
- `acquire_token_lock`：空锁或锁已过期（`expires_at_epoch <= now`）或同 owner 可重入时获得锁；
- `renew_token_lock`：仅持有者可续期；
- `release_token_lock`：持有者正常释放，或管理员强制释放；
- `drive_token_lock`：上下文管理器封装。
"""

from __future__ import annotations

from contextlib import contextmanager
import time
from typing import Iterator

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.drive_account_token_lock import DriveAccountTokenLock


def acquire_token_lock(
    db: Session,
    *,
    account_id: int,
    owner: str,
    refresh_token: str | None = None,
    ttl_seconds: float = 30.0,
) -> bool:
    aid = int(account_id)
    now = time.time()
    exp = now + max(1.0, float(ttl_seconds))
    row = db.get(DriveAccountTokenLock, aid)
    if row is not None:
        if row.owner == owner or float(row.expires_at_epoch or 0) <= now:
            row.owner = owner
            if refresh_token is not None:
                row.refresh_token = refresh_token
            row.locked_at_epoch = now
            row.expires_at_epoch = exp
            db.flush()
            return True
        return False

    try:
        with db.begin_nested():
            db.add(
                DriveAccountTokenLock(
                    account_id=aid,
                    owner=owner,
                    refresh_token=refresh_token,
                    locked_at_epoch=now,
                    expires_at_epoch=exp,
                )
            )
            db.flush()
        return True
    except IntegrityError:
        return False


def renew_token_lock(
    db: Session,
    *,
    account_id: int,
    owner: str,
    ttl_seconds: float = 30.0,
) -> bool:
    row = db.get(DriveAccountTokenLock, int(account_id))
    if row is None or row.owner != owner:
        return False
    now = time.time()
    row.expires_at_epoch = now + max(1.0, float(ttl_seconds))
    db.flush()
    return True


def release_token_lock(db: Session, *, account_id: int, owner: str | None = None) -> bool:
    stmt = delete(DriveAccountTokenLock).where(DriveAccountTokenLock.account_id == int(account_id))
    if owner is not None:
        stmt = stmt.where(DriveAccountTokenLock.owner == owner)
    res = db.execute(stmt)
    db.flush()
    return bool(getattr(res, "rowcount", 0))


def list_token_locks(db: Session) -> list[dict]:
    now = time.time()
    rows = list(db.scalars(select(DriveAccountTokenLock).order_by(DriveAccountTokenLock.account_id.asc())).all())
    return [
        {
            "account_id": r.account_id,
            "owner": r.owner,
            "locked_at_epoch": r.locked_at_epoch,
            "expires_at_epoch": r.expires_at_epoch,
            "expired": float(r.expires_at_epoch or 0) <= now,
        }
        for r in rows
    ]


def purge_expired_locks(db: Session) -> int:
    now = time.time()
    res = db.execute(delete(DriveAccountTokenLock).where(DriveAccountTokenLock.expires_at_epoch <= now))
    db.flush()
    return int(getattr(res, "rowcount", 0) or 0)


def acquire_token_lock_with_wait(
    db: Session,
    *,
    account_id: int,
    owner: str,
    refresh_token: str | None = None,
    ttl_seconds: float = 30.0,
    wait_seconds: float = 3.0,
    poll_interval: float = 0.1,
) -> bool:
    deadline = time.time() + max(0.0, float(wait_seconds))
    while True:
        if acquire_token_lock(
            db,
            account_id=account_id,
            owner=owner,
            refresh_token=refresh_token,
            ttl_seconds=ttl_seconds,
        ):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(max(0.02, float(poll_interval)))


@contextmanager
def drive_token_lock(
    db: Session,
    *,
    account_id: int,
    owner: str,
    refresh_token: str | None = None,
    ttl_seconds: float = 30.0,
    wait_seconds: float = 0.0,
) -> Iterator[bool]:
    acquired = (
        acquire_token_lock_with_wait(
            db,
            account_id=account_id,
            owner=owner,
            refresh_token=refresh_token,
            ttl_seconds=ttl_seconds,
            wait_seconds=wait_seconds,
        )
        if wait_seconds > 0
        else acquire_token_lock(
            db,
            account_id=account_id,
            owner=owner,
            refresh_token=refresh_token,
            ttl_seconds=ttl_seconds,
        )
    )
    try:
        yield acquired
    finally:
        if acquired:
            release_token_lock(db, account_id=account_id, owner=owner)
