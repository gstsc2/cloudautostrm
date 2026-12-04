from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.settings import settings
from app.db.drivers import DatabaseDriver, create_database_driver

logger = logging.getLogger(__name__)


def _mask_url(url: str) -> str:
    return re.sub(r"(://[^:/@]+):[^@]*@", r"\1:***@", url)


@dataclass(frozen=True)
class DatabaseRuntime:
    driver: DatabaseDriver
    engine: object
    SessionLocal: sessionmaker


def build_runtime(*, for_migrations: bool = False) -> DatabaseRuntime:
    driver = create_database_driver(settings)
    errors = driver.validation_errors()
    if errors:
        raise RuntimeError("; ".join(errors))
    driver.prepare_environment()
    logger.info("database driver=%s url=%s", driver.name, _mask_url(driver.url))
    engine = create_engine(
        driver.url,
        connect_args=driver.connect_args(),
        **driver.engine_kwargs(for_migrations=for_migrations),
    )
    driver.configure_engine(engine)
    try:
        with engine.connect() as conn:
            conn.execute(text(driver.healthcheck_sql()))
    except Exception as exc:
        raise RuntimeError(
            f"数据库连接失败 driver={driver.name} url={_mask_url(driver.url)}: {exc}"
        ) from exc
    session_local = sessionmaker(bind=engine, autocommit=False, autoflush=False, future=True)
    return DatabaseRuntime(driver=driver, engine=engine, SessionLocal=session_local)


runtime = build_runtime()
driver = runtime.driver
engine = runtime.engine
SessionLocal = runtime.SessionLocal


@contextmanager
def session_scope(
    *,
    bind: Any = None,
    auto_commit: bool = True,
    writer_module: str | None = None,
    writer_action: str = "write",
    rid: str | None = None,
) -> Iterator[Session]:
    """统一短会话上下文：
    1. bind 不为空时基于 bind 构造独立会话（复用调用方引擎，杜绝测试/双库隔离击穿）；
    2. writer_module 指定时自动包裹 task_heartbeat.track_db_writer(...)；
    3. 正常退出且 auto_commit=True 时 commit，异常必 rollback，finally 必 close。
    """
    if bind is not None:
        db = sessionmaker(bind=bind, autocommit=False, autoflush=False, future=True)()
    else:
        import sys as _sys

        sess_mod = _sys.modules.get("app.db.session")
        factory = getattr(sess_mod, "SessionLocal", SessionLocal) if sess_mod is not None else SessionLocal
        db = factory()

    if writer_module:
        from app.services import task_heartbeat

        writer_ctx = task_heartbeat.track_db_writer(writer_module, writer_action, rid=rid)
    else:
        writer_ctx = nullcontext()

    with writer_ctx:
        try:
            yield db
            if auto_commit:
                db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
