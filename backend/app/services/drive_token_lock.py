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
from typing import Any, Iterator

from sqlalchemy import delete, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.drive_account_token_lock import DriveAccountTokenLock
import logging
logger = logging.getLogger(__name__)


def acquire_token_lock(
    db: Session,
    *,
    account_id: int,
    owner: str,
    refresh_token: str | None = None,
    ttl_seconds: float = 30.0,
) -> bool:
    """P1-1 (B-02): 原子 CAS 抢占或重入 Token 锁，杜绝过期锁双抢占竞态。"""
    aid = int(account_id)
    now = time.time()
    exp = now + max(1.0, float(ttl_seconds))

    # 1. 原子 CAS：仅当同 owner 重入或已过期（expires_at_epoch <= now）时更新并返回 rowcount == 1
    values: dict[str, Any] = {
        "owner": owner,
        "locked_at_epoch": now,
        "expires_at_epoch": exp,
    }
    if refresh_token is not None:
        values["refresh_token"] = refresh_token
    res = db.execute(
        update(DriveAccountTokenLock)
        .where(
            DriveAccountTokenLock.account_id == aid,
            (DriveAccountTokenLock.owner == owner) | (DriveAccountTokenLock.expires_at_epoch <= now),
        )
        .values(**values)
    )
    if int(getattr(res, "rowcount", 0) or 0) == 1:
        db.flush()
        return True

    # 2. 若行尚不存在则通过 SAVEPOINT + Core insert 原子插入（避免 ORM Identity Map 冲突告警）
    try:
        with db.begin_nested():
            db.execute(
                insert(DriveAccountTokenLock).values(
                    account_id=aid,
                    owner=owner,
                    refresh_token=refresh_token,
                    locked_at_epoch=now,
                    expires_at_epoch=exp,
                )
            )
            db.flush()
        return True
    except IntegrityError as _exc:
        logger.debug("handled exception at services/drive_token_lock.py:59: %s", _exc)
        return False


def verify_token_lock_owner(
    db: Session,
    *,
    account_id: int,
    owner: str,
) -> bool:
    """Verify the DB token lock row is still validly held by `owner` (fencing check)."""
    row = db.scalar(
        select(DriveAccountTokenLock)
        .where(DriveAccountTokenLock.account_id == int(account_id))
        .execution_options(populate_existing=True)
    )
    if row is None or row.owner != owner:
        return False
    return float(row.expires_at_epoch or 0.0) > time.time()


def renew_token_lock(
    db: Session,
    *,
    account_id: int,
    owner: str,
    ttl_seconds: float = 30.0,
) -> bool:
    now = time.time()
    exp = now + max(1.0, float(ttl_seconds))
    res = db.execute(
        update(DriveAccountTokenLock)
        .where(
            DriveAccountTokenLock.account_id == int(account_id),
            DriveAccountTokenLock.owner == owner,
            DriveAccountTokenLock.expires_at_epoch > now,
        )
        .values(expires_at_epoch=exp)
    )
    db.flush()
    return int(getattr(res, "rowcount", 0) or 0) == 1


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
    allow_rollback: bool = True,
) -> bool:
    deadline = time.time() + max(0.0, float(wait_seconds))
    while True:
        # P1-1 (B-02): 独立会话每次轮询前结束旧快照，共享会话仅 expire_all 绝不静默回滚调用方事务
        if allow_rollback:
            db.rollback()
        else:
            db.expire_all()
        if acquire_token_lock(
            db,
            account_id=account_id,
            owner=owner,
            refresh_token=refresh_token,
            ttl_seconds=ttl_seconds,
        ):
            return True
        # 抢锁失败后立即释放本次探测事务与锁，严禁带活跃事务 sleep 阻塞持锁方释放
        if allow_rollback:
            db.rollback()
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
