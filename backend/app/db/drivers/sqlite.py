from __future__ import annotations

import os
import sqlite3

from sqlalchemy import Engine, event
from sqlalchemy.pool import NullPool, QueuePool

from app.db.drivers.base import DatabaseDriver
from app.db.memory_profile import apply_sqlite_profile


def _sqlite_busy_timeout_ms(default_ms: int = 15000) -> int:
    raw = os.getenv("SQLITE_BUSY_TIMEOUT_MS", str(default_ms)).strip()
    try:
        return max(2000, min(60000, int(raw)))
    except ValueError:
        return default_ms


class SQLiteDriver(DatabaseDriver):
    name = "sqlite3"

    @property
    def url(self) -> str:
        return self.settings.database_url

    @property
    def path(self) -> str:
        return self.settings.resolved_sqlite_path

    def connect_args(self) -> dict[str, object]:
        # R2-65: 连接初始化阶段保持默认 8s 快速超时（可通过 SQLITE_BUSY_TIMEOUT_MS 调整），
        # connect 钩子会随后将单连接 PRAGMA busy_timeout 设为 15000ms。
        timeout_sec = max(2.0, _sqlite_busy_timeout_ms(8000) / 1000.0)
        return {"check_same_thread": False, "timeout": timeout_sec}

    def engine_kwargs(self, *, for_migrations: bool = False) -> dict[str, object]:
        url = str(getattr(self.settings, "database_url", "") or "").strip()
        is_memory = ":memory:" in url or url == "sqlite://"
        if for_migrations or os.getenv("XXM_TESTING") == "1" or is_memory:
            return {"future": True, "poolclass": NullPool}
        app_role = str(os.getenv("APP_ROLE") or getattr(self.settings, "app_role", "all") or "all").strip().lower()
        # 严格忽略 DB_POOL_SIZE / DB_MAX_OVERFLOW（防止 Dockerfile 播放面 MySQL 环境变量 10/20 误套用到 SQLite）
        if app_role == "playback":
            pool_size, max_overflow = 2, 2
        else:
            pool_size, max_overflow = 4, 6
        return {
            "future": True,
            "poolclass": QueuePool,
            "pool_size": pool_size,
            "max_overflow": max_overflow,
            "pool_timeout": 30,
            "pool_recycle": 300,
            "pool_use_lifo": True,
        }

    def prepare_environment(self) -> None:
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        self._ensure_pragmas()

    def configure_engine(self, engine: Engine) -> None:
        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_connection, _connection_record):
            cur = dbapi_connection.cursor()
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA temp_store=MEMORY")
            cur.execute(f"PRAGMA busy_timeout={_sqlite_busy_timeout_ms()}")
            # R2-95: 显式启用 SQLite 外键约束，保证 ON DELETE CASCADE / SET NULL 生效
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        event.listen(engine, "connect", apply_sqlite_profile)
        event.listen(engine, "checkout", apply_sqlite_profile)

    def is_lock_error(self, exc: Exception) -> bool:
        msg = str(exc).lower()
        return "database is locked" in msg or "database table is locked" in msg

    def cache_dir(self, explicit_dir: str | None = None) -> str:
        if explicit_dir and str(explicit_dir).strip():
            return str(explicit_dir).strip()
        return os.path.join(os.path.dirname(self.path) or self.settings.resolved_app_data_dir, "cache", "proxy_image")

    def _ensure_pragmas(self) -> None:
        busy_ms = _sqlite_busy_timeout_ms()
        is_new_empty = (not os.path.exists(self.path)) or (os.path.getsize(self.path) == 0)
        conn = sqlite3.connect(self.path, timeout=max(2.0, busy_ms / 1000.0))
        try:
            cur = conn.cursor()
            cur.execute("PRAGMA page_count")
            page_row = cur.fetchone()
            page_count = int(page_row[0]) if page_row and page_row[0] is not None else 0
            # 严禁对存量非空库执行 auto_vacuum=FULL 或 VACUUM 锁死 Wave 0 启动，仅全新 0 页空库建表前设置 INCREMENTAL
            if is_new_empty or page_count == 0:
                cur.execute("PRAGMA auto_vacuum=INCREMENTAL")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute(f"PRAGMA busy_timeout={busy_ms}")
            conn.commit()
            cur.close()
        finally:
            conn.close()
