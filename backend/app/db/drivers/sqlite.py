from __future__ import annotations

import os
import sqlite3

from sqlalchemy import Engine, event
from sqlalchemy.pool import NullPool

from app.db.drivers.base import DatabaseDriver


def _sqlite_busy_timeout_ms() -> int:
    raw = os.getenv("SQLITE_BUSY_TIMEOUT_MS", "8000").strip()
    try:
        return max(2000, min(60000, int(raw)))
    except ValueError:
        return 8000


class SQLiteDriver(DatabaseDriver):
    name = "sqlite3"

    @property
    def url(self) -> str:
        return self.settings.database_url

    @property
    def path(self) -> str:
        return self.settings.resolved_sqlite_path

    def connect_args(self) -> dict[str, object]:
        # R2-65: 将默认锁等待超时从 30s 降至 8s（可通过 SQLITE_BUSY_TIMEOUT_MS 调整），
        # 配合全局 503 DB_BUSY 快速返回，避免前台写请求卡死 30 秒才 500。
        timeout_sec = max(2.0, _sqlite_busy_timeout_ms() / 1000.0)
        return {"check_same_thread": False, "timeout": timeout_sec}

    def engine_kwargs(self, *, for_migrations: bool = False) -> dict[str, object]:
        kwargs: dict[str, object] = {"future": True}
        kwargs["poolclass"] = NullPool
        return kwargs

    def prepare_environment(self) -> None:
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        self._ensure_pragmas()

    def configure_engine(self, engine: Engine) -> None:
        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_connection, _connection_record):
            cur = dbapi_connection.cursor()
            # Keep connect-time PRAGMA setup strictly connection-local.
            # Persistent database PRAGMAs such as auto_vacuum/journal_mode are
            # applied once during prepare_environment(); reapplying them on each
            # new connection under NullPool can contend for write locks.
            cur.execute(f"PRAGMA busy_timeout={_sqlite_busy_timeout_ms()}")
            # R2-95: 显式启用 SQLite 外键约束，保证 ON DELETE CASCADE / SET NULL 生效
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

    def is_lock_error(self, exc: Exception) -> bool:
        msg = str(exc).lower()
        return "database is locked" in msg or "database table is locked" in msg

    def cache_dir(self, explicit_dir: str | None = None) -> str:
        if explicit_dir and str(explicit_dir).strip():
            return str(explicit_dir).strip()
        return os.path.join(os.path.dirname(self.path) or self.settings.resolved_app_data_dir, "cache", "proxy_image")

    def _ensure_pragmas(self) -> None:
        busy_ms = _sqlite_busy_timeout_ms()
        conn = sqlite3.connect(self.path, timeout=max(2.0, busy_ms / 1000.0))
        try:
            cur = conn.cursor()
            cur.execute("PRAGMA auto_vacuum")
            row = cur.fetchone()
            current_mode = int(row[0]) if row and row[0] is not None else 0
            if current_mode != 1:
                cur.execute("PRAGMA auto_vacuum=FULL")
                conn.commit()
                cur.execute("VACUUM")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute(f"PRAGMA busy_timeout={busy_ms}")
            conn.commit()
            cur.close()
        finally:
            conn.close()
