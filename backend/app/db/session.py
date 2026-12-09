from __future__ import annotations

from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
import logging
import time
from typing import TypeVar

from sqlalchemy.exc import OperationalError, PendingRollbackError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.db.runtime import SessionLocal, driver, engine, session_scope
from app.db.uow import UnitOfWork, unit_of_work

logger = logging.getLogger(__name__)
_T = TypeVar("_T")


def is_lock_error(exc: Exception) -> bool:
    if driver.is_lock_error(exc):
        return True
    orig = getattr(exc, "orig", None)
    if isinstance(orig, Exception) and driver.is_lock_error(orig):
        return True
    cause = getattr(exc, "__cause__", None)
    if isinstance(cause, Exception) and driver.is_lock_error(cause):
        return True
    ctx = getattr(exc, "__context__", None)
    if isinstance(ctx, Exception) and driver.is_lock_error(ctx):
        return True
    msg = str(exc or "").lower()
    return (
        "database is locked" in msg
        or "database table is locked" in msg
        or "lock wait timeout" in msg
        or "deadlock found" in msg
    )


def is_sqlite_locked_error(exc: Exception) -> bool:
    return is_lock_error(exc)


def with_db_retry(
    db: Session,
    fn: Callable[[], _T],
    *,
    attempts: int = 3,
    base_delay: float = 0.35,
    module: str = "db",
    action: str = "write",
    rid: str | None = None,
) -> _T:
    """R2-74 / R2-76: 统一写锁重试封装 —— 撞锁立刻 rollback 退避重试，并登记 writer_holder 便于溯源。"""
    from app.services import task_heartbeat

    max_tries = max(1, int(attempts))
    last_exc: Exception | None = None
    with task_heartbeat.track_db_writer(module, action, rid=rid):
        for attempt in range(max_tries):
            try:
                return fn()
            except (OperationalError, PendingRollbackError, Exception) as exc:
                if not is_lock_error(exc):
                    raise
                last_exc = exc
                try:
                    db.rollback()
                except Exception as _exc:
                    logger.warning("handled exception at db/session.py:69: %s", _exc)
                if attempt + 1 >= max_tries:
                    logger.warning(
                        "DB write lock exhausted module=%s action=%s rid=%s attempts=%s err=%s",
                        module,
                        action,
                        rid or "-",
                        max_tries,
                        exc,
                    )
                    raise
                delay = max(0.05, float(base_delay)) * (attempt + 1)
                logger.warning(
                    "DB write locked, rolling back and retrying module=%s action=%s rid=%s attempt=%s/%s delay=%.2fs",
                    module,
                    action,
                    rid or "-",
                    attempt + 1,
                    max_tries,
                    delay,
                )
                time.sleep(delay)
    assert last_exc is not None
    raise last_exc


def healthcheck_sql() -> str:
    return driver.healthcheck_sql()


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@contextmanager
def session_from_db(
    db: Session,
    *,
    auto_commit: bool = True,
    writer_module: str | None = None,
    writer_action: str = "write",
    rid: str | None = None,
) -> Iterator[Session]:
    """基于调用方 Session 所属引擎另起独立短事务（保持多库/测试引擎隔离，严禁与主事务混做 DDL/inspect）。"""
    with session_scope(
        bind=db.get_bind(),
        auto_commit=auto_commit,
        writer_module=writer_module,
        writer_action=writer_action,
        rid=rid,
    ) as isolated_db:
        yield isolated_db


@contextmanager
def isolated_short_session(db: Session) -> Iterator[Session]:
    """基于调用方 Session 所属引擎打开独立短会话（expire_on_commit=False），严禁触碰调用方事务。"""
    bind = db.get_bind()
    target_bind = getattr(bind, "engine", bind)
    factory = sessionmaker(
        bind=target_bind,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
        future=True,
    )
    sdb = factory()
    try:
        yield sdb
    finally:
        sdb.close()


def sqlite_session_holds_write_lock(db: Session) -> bool:
    """仅在 SQLite 方言且调用方 Session 处于事务中时，检查已借出连接是否已持有写事务（raw_conn.in_transaction）。

    绝不触发 autoflush、绝不新开连接；MySQL 等非 SQLite 方言直接返回 False。
    """
    try:
        bind = db.get_bind()
    except (AttributeError, RuntimeError, SQLAlchemyError) as exc:
        logger.debug("sqlite_session_holds_write_lock bind check skipped: %s", exc)
        return False
    target_bind = getattr(bind, "engine", bind)
    dialect = getattr(target_bind, "dialect", None)
    if getattr(dialect, "name", "") != "sqlite":
        return False
    if not db.in_transaction():
        return False
    tx = db.get_transaction()
    visited: set[int] = set()
    while tx is not None and id(tx) not in visited:
        visited.add(id(tx))
        conns = getattr(tx, "_connections", None)
        if isinstance(conns, dict):
            for entry in conns.values():
                conn = entry[0] if isinstance(entry, tuple) and entry else entry
                dbapi_conn = getattr(conn, "connection", None)
                raw_conn = (
                    getattr(dbapi_conn, "driver_connection", None)
                    or getattr(dbapi_conn, "dbapi_connection", None)
                    or dbapi_conn
                )
                if getattr(raw_conn, "in_transaction", False) is True:
                    return True
        tx = getattr(tx, "parent", None)
    return False


def get_uow() -> Generator[UnitOfWork, None, None]:
    with unit_of_work() as uow:
        yield uow


__all__ = [
    "SessionLocal",
    "UnitOfWork",
    "driver",
    "engine",
    "get_db",
    "get_uow",
    "healthcheck_sql",
    "is_lock_error",
    "is_sqlite_locked_error",
    "isolated_short_session",
    "session_from_db",
    "session_scope",
    "sqlite_session_holds_write_lock",
    "unit_of_work",
    "with_db_retry",
]
