"""Process memory samples and per-connection SQLite page cache budgets."""
from __future__ import annotations

import ctypes
import gc
import logging
import os
from contextlib import ExitStack, contextmanager
from pathlib import Path
import sys
from threading import RLock
import time

from sqlalchemy.pool import QueuePool

logger = logging.getLogger(__name__)
_GIB = 1024**3
_TIERS = {"eco": (2048, 0), "balanced": (4096, 64), "performance": (8192, 128)}
MODES = ("auto", *_TIERS)
_LOCK = RLock()
_PROFILE_EPOCH = 0
_MODE = "auto"
_SAMPLE = None
_EXPIRES = 0.0
_EFFECTIVE = None


def _read(path: str) -> str:
    try:
        return Path(path).read_text(encoding="ascii").strip()
    except (OSError, UnicodeError) as exc:
        logger.debug("Memory counter unavailable %s: %s", path, type(exc).__name__)
        return ""


def _number(raw: str) -> int:
    if not raw or raw == "max":
        return 0
    try:
        return max(0, int(raw))
    except ValueError:
        logger.debug("Ignoring a malformed memory counter")
        return 0


def _windows_memory() -> tuple[int, int | None, int]:
    # MEMORYSTATUSEX consists of two DWORDs followed by seven DWORDLONGs.
    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32), ("values", ctypes.c_uint64 * 7)]

    class Counters(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("faults", ctypes.c_uint32), ("values", ctypes.c_size_t * 8)]

    status, counters = Status(), Counters()
    status.length, counters.size = ctypes.sizeof(status), ctypes.sizeof(counters)
    kernel = ctypes.windll.kernel32
    ok = kernel.GlobalMemoryStatusEx(ctypes.byref(status))
    ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.c_void_p(-1), ctypes.byref(counters), counters.size)
    return status.values[0], status.values[1] if ok else None, counters.values[1]


def _sample_memory() -> dict:
    limit = current = 0
    source = "host"
    for kind, cap, used in (
        ("cgroup_v2", "memory.max", "memory.current"),
        ("cgroup_v1", "memory/memory.limit_in_bytes", "memory/memory.usage_in_bytes"),
    ):
        value = _number(_read("/sys/fs/cgroup/" + cap))
        if 0 < value < 1 << 60:
            limit, current, source = value, _number(_read("/sys/fs/cgroup/" + used)), kind
            break
    mem = {}
    for line in _read("/proc/meminfo").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in ("MemTotal:", "MemAvailable:"):
            mem[parts[0]] = _number(parts[1]) * 1024
    total, available = mem.get("MemTotal:", 0), mem.get("MemAvailable:")
    stat = _read("/proc/self/statm").split()
    rss = 0
    if len(stat) >= 2:
        rss = _number(stat[1]) * (os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096)
    if sys.platform == "win32" and (not total or not rss):
        try:
            win_total, win_avail, win_rss = _windows_memory()
            if not total:
                total, available = win_total, win_avail
                if not limit:
                    source = "windows"
            rss = rss or win_rss
        except (OSError, AttributeError) as exc:
            logger.debug("Windows memory sample unavailable: %s", type(exc).__name__)
    effective = min(total, limit) if limit and total else limit or total
    if limit and total and total < limit:
        source = "host"
    if limit and current:
        pct = current / effective * 100
    elif total and available is not None:
        pct = max(0, total - available) / total * 100
    else:
        pct = rss / effective * 100 if effective else 0.0
    return dict(effective_limit_bytes=effective, memory_limit_source=source if effective else "unknown",
                usage_pct=pct, process_rss_bytes=rss)


def detect_memory_environment(*, force: bool = False) -> dict:
    global _SAMPLE, _EXPIRES, _PROFILE_EPOCH, _EFFECTIVE
    with _LOCK:
        if force or _SAMPLE is None or time.monotonic() >= _EXPIRES:
            _SAMPLE = _sample_memory()
            # Publish pressure transitions before extending the checkout fast path.
            profile = resolve_memory_profile(_MODE, _SAMPLE)
            if _EFFECTIVE is not None and _EFFECTIVE != profile:
                _PROFILE_EPOCH += 1
            _EFFECTIVE = profile
            _EXPIRES = time.monotonic() + 5
        return _SAMPLE.copy()


def resolve_memory_profile(mode: str, env: dict | None = None) -> dict:
    if mode not in MODES:
        raise ValueError("无效的内存档位")
    env = detect_memory_environment() if env is None else env
    limit = env["effective_limit_bytes"]
    tier = mode
    if mode == "auto":
        tier = "eco" if limit <= 2 * _GIB else "balanced" if limit < 8 * _GIB else "performance"
    pressure = env["usage_pct"] >= 80.0
    if pressure:
        tier = "eco"
    kib, mmap_mb = _TIERS[tier]
    return dict(mode=mode, resolved_tier=tier, pressure_clamped=pressure,
                effective_cache_kib_per_conn=kib, effective_mmap_mb=mmap_mb)


def set_memory_profile(mode: str) -> None:
    global _MODE, _PROFILE_EPOCH, _EFFECTIVE
    if mode not in MODES:
        raise ValueError("无效的内存档位")
    with _LOCK:
        _MODE = mode
        _EFFECTIVE = resolve_memory_profile(mode, _SAMPLE) if _SAMPLE else None
        _PROFILE_EPOCH += 1


def _current(*, force=False):
    with _LOCK:
        env = detect_memory_environment(force=force)
        return _PROFILE_EPOCH, _EFFECTIVE or resolve_memory_profile(_MODE, env), env


def _set_sqlite_budget(execute, profile: dict) -> None:
    execute(f"PRAGMA cache_size=-{profile['effective_cache_kib_per_conn']}").close()
    execute(f"PRAGMA mmap_size={profile['effective_mmap_mb'] * 1024**2}").close()


def apply_sqlite_profile(dbapi_connection, connection_record, connection_proxy=None) -> None:
    """SQLAlchemy connect and checkout hook. A changed sample can also change the epoch."""
    info = connection_record.info
    if time.monotonic() < _EXPIRES and info.get("mem_epoch") == _PROFILE_EPOCH:
        return
    epoch, profile, _ = _current()
    if info.get("mem_epoch") != epoch:
        kib = profile["effective_cache_kib_per_conn"]
        _set_sqlite_budget(dbapi_connection.execute, profile)
        if profile["pressure_clamped"] or info.get("mem_kib", 0) > kib:
            dbapi_connection.execute("PRAGMA shrink_memory").close()
        info.update(mem_epoch=epoch, mem_kib=kib)


@contextmanager
def sqlite_heavy_scan_boost(session_or_conn):
    """Only change the connection borrowed by this scan. Never end its transaction."""
    bind = session_or_conn.get_bind() if hasattr(session_or_conn, "get_bind") else session_or_conn
    if bind.dialect.name != "sqlite":
        yield
        return
    conn = session_or_conn if hasattr(session_or_conn, "exec_driver_sql") else session_or_conn.connection()
    entry_epoch, profile, env = _current(force=True)
    kib = 16384 if env["usage_pct"] < 65 else profile["effective_cache_kib_per_conn"]
    try:
        conn.exec_driver_sql(f"PRAGMA cache_size=-{kib}").close()
        if profile["pressure_clamped"]:
            conn.exec_driver_sql("PRAGMA mmap_size=0").close()
            conn.exec_driver_sql("PRAGMA shrink_memory").close()
        yield
    finally:
        if not conn.closed and not conn.invalidated:
            epoch, profile, _ = _current(force=True)
            conn.exec_driver_sql(f"PRAGMA cache_size=-{profile['effective_cache_kib_per_conn']}").close()
            if epoch != entry_epoch:
                conn.exec_driver_sql(f"PRAGMA mmap_size={profile['effective_mmap_mb'] * 1024**2}").close()
            conn.exec_driver_sql("PRAGMA shrink_memory").close()


def _shrink_idle_sqlite_connections(engine) -> None:
    pool = engine.pool
    # StaticPool shares a handle with its callers and NullPool keeps no idle handles.
    if not isinstance(pool, QueuePool) or not pool.checkedin():
        return
    _current(force=True)
    # Keep checkouts distinct even with pool_use_lifo. ExitStack returns them on any failure.
    with ExitStack() as borrowed:
        for _ in range(min(pool.checkedin(), 12)):
            # QueuePool has no public try-checkout. Keep the check and checkout atomic
            # under its reentrant queue lock so another thread cannot take the last slot.
            with pool._pool.mutex:
                if not pool.checkedin():
                    break
                conn = borrowed.enter_context(engine.connect())
            try:
                _, profile, _ = _current()
                _set_sqlite_budget(conn.exec_driver_sql, profile)
                conn.exec_driver_sql("PRAGMA shrink_memory").close()
            except Exception as exc:
                logger.debug("SQLite connection cleanup skipped: %s", type(exc).__name__)


def release_db_and_python_memory(*, bind=None) -> None:
    """Best effort, outside ORM sessions. Avoid borrowing shared in-memory SQLite handles."""
    try:
        gc.collect()
        if bind is None:
            from app.db.runtime import engine
            bind = engine
        target = getattr(bind, "engine", bind)
        if target.dialect.name == "sqlite":
            _shrink_idle_sqlite_connections(target)
    except Exception as exc:
        logger.debug("Memory cleanup skipped: %s", type(exc).__name__)
    finally:
        gc.collect()
    if sys.platform.startswith("linux"):
        try:
            # Look up the current allocator without assuming a glibc soname on musl.
            trim = getattr(ctypes.CDLL(None), "malloc_trim", None)
            if trim is not None:
                trim(0)
        except Exception as exc:
            logger.debug("Heap trim unavailable: %s", type(exc).__name__)
