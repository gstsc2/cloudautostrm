"""F-054 / v2.60.0 Stage 2: 播放加速（(drive_key, fid, size) 绑定片头首段 LRU 磁盘缓存 + 锁外随机原子替换）。"""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Any

from sqlalchemy.orm import Session

from app.core.settings import settings
from app.services.system_config_store import read_config_raw, write_config_raw

logger = logging.getLogger(__name__)

ACCEL_CONFIG_KEY = "playback_accel_config"

DEFAULT_ACCEL_CONFIG: dict[str, Any] = {
    "head_cache_enabled": True,
    "head_cache_mb_per_file": 16,
    "head_cache_max_total_mb": 512,
    "prefetch_chunks": 1,
    "nginx_zero_buffering": True,
}

_CACHE_LOCK = threading.Lock()
_HITS = 0
_MISSES = 0
_INFLIGHT_WRITES: set[str] = set()
_CONFIG_CACHE_LOCK = threading.Lock()
_CONFIG_CACHE_VAL: dict[str, Any] | None = None
_CONFIG_CACHE_EXP: float = 0.0
_CONFIG_CACHE_TTL: float = 30.0
_CONFIG_REFRESH_INFLIGHT: bool = False
_CONFIG_LAST_FAIL_MONO: float = 0.0
_CONFIG_FAIL_COOLDOWN: float = 2.0


def _normalize_accel_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    data = dict(raw or {})
    return {
        "head_cache_enabled": bool(data.get("head_cache_enabled", True)),
        "head_cache_mb_per_file": max(2, min(64, int(data.get("head_cache_mb_per_file") or 16))),
        "head_cache_max_total_mb": max(64, min(8192, int(data.get("head_cache_max_total_mb") or 512))),
        "prefetch_chunks": max(1, min(4, int(data.get("prefetch_chunks") or 1))),
        "nginx_zero_buffering": True,
    }


def load_accel_config(db: Session) -> dict[str, Any]:
    raw = read_config_raw(db, ACCEL_CONFIG_KEY)
    parsed = raw if isinstance(raw, dict) else {}
    cfg = _normalize_accel_config(parsed)
    with _CONFIG_CACHE_LOCK:
        global _CONFIG_CACHE_VAL, _CONFIG_CACHE_EXP
        _CONFIG_CACHE_VAL = dict(cfg)
        _CONFIG_CACHE_EXP = time.monotonic() + _CONFIG_CACHE_TTL
    return cfg


def save_accel_config(db: Session, patch: dict[str, Any]) -> dict[str, Any]:
    current = load_accel_config(db)
    merged = {**current, **{k: v for k, v in patch.items() if v is not None}}
    cfg = _normalize_accel_config(merged)
    write_config_raw(db, ACCEL_CONFIG_KEY, cfg, commit=False)
    with _CONFIG_CACHE_LOCK:
        global _CONFIG_CACHE_VAL, _CONFIG_CACHE_EXP
        _CONFIG_CACHE_VAL = dict(cfg)
        _CONFIG_CACHE_EXP = time.monotonic() + _CONFIG_CACHE_TTL
    return cfg


def invalidate_accel_config_cache() -> None:
    """M-5: 使进程内播放加速配置缓存立即失效（供 playback_sync 跨进程热同步调用）。"""
    global _CONFIG_CACHE_VAL, _CONFIG_CACHE_EXP, _CONFIG_LAST_FAIL_MONO
    with _CONFIG_CACHE_LOCK:
        _CONFIG_CACHE_VAL = None
        _CONFIG_CACHE_EXP = 0.0
        _CONFIG_LAST_FAIL_MONO = 0.0


def refresh_accel_config_from_db() -> dict[str, Any]:
    """M-5: 使用独立短会话刷新播放加速配置并回写进程内缓存（不跨网络 I/O）。"""
    global _CONFIG_LAST_FAIL_MONO
    try:
        from app.db.session import session_scope

        with session_scope(auto_commit=False) as db:
            return load_accel_config(db)
    except Exception as exc:
        with _CONFIG_CACHE_LOCK:
            _CONFIG_LAST_FAIL_MONO = time.monotonic()
            fallback = dict(_CONFIG_CACHE_VAL) if _CONFIG_CACHE_VAL is not None else dict(DEFAULT_ACCEL_CONFIG)
        logger.debug("playback_accel refresh_accel_config_from_db skipped: %s", exc)
        return fallback


def _is_in_running_event_loop() -> bool:
    import asyncio

    get_loop = getattr(asyncio, "_get_running_loop", None)
    if callable(get_loop):
        return get_loop() is not None
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError as exc:
        logger.debug("playback_accel no running event loop: %s", exc)
        return False


def _schedule_bg_config_refresh() -> None:
    global _CONFIG_REFRESH_INFLIGHT
    with _CONFIG_CACHE_LOCK:
        if _CONFIG_REFRESH_INFLIGHT:
            return
        if _CONFIG_LAST_FAIL_MONO > 0.0 and (time.monotonic() - _CONFIG_LAST_FAIL_MONO) < _CONFIG_FAIL_COOLDOWN:
            return
        _CONFIG_REFRESH_INFLIGHT = True

    def _run() -> None:
        global _CONFIG_REFRESH_INFLIGHT
        try:
            refresh_accel_config_from_db()
        finally:
            with _CONFIG_CACHE_LOCK:
                _CONFIG_REFRESH_INFLIGHT = False

    try:
        from app.services.background_jobs import background_job_manager

        submit_eph = getattr(background_job_manager, "submit_ephemeral", None)
        if callable(submit_eph):
            if submit_eph(_run, name="playback-accel-cfg-refresh") is not None:
                return
    except Exception as exc:
        logger.debug("playback_accel bg refresh submit skipped: %s", exc)
    with _CONFIG_CACHE_LOCK:
        _CONFIG_REFRESH_INFLIGHT = False


def get_cached_accel_config_fast() -> dict[str, Any]:
    """M-5: 读取进程内播放加速配置；过期/未加载时同步线程直刷短会话，事件循环内异步刷新并保旧值不退回默认。"""
    now_m = time.monotonic()
    with _CONFIG_CACHE_LOCK:
        cached = dict(_CONFIG_CACHE_VAL) if _CONFIG_CACHE_VAL is not None else None
        if cached is not None and now_m < _CONFIG_CACHE_EXP:
            return cached
        in_fail_cooldown = _CONFIG_LAST_FAIL_MONO > 0.0 and (now_m - _CONFIG_LAST_FAIL_MONO) < _CONFIG_FAIL_COOLDOWN
    if in_fail_cooldown:
        return cached if cached is not None else dict(DEFAULT_ACCEL_CONFIG)
    if _is_in_running_event_loop():
        _schedule_bg_config_refresh()
        return cached if cached is not None else dict(DEFAULT_ACCEL_CONFIG)
    return refresh_accel_config_from_db()


async def get_cached_accel_config_async() -> dict[str, Any]:
    """M-5: 供异步流代理使用；首次冷未命中 via asyncio.to_thread 读 DB（不堵事件循环），已缓存过期时保旧值并后台刷新。"""
    import asyncio

    now_m = time.monotonic()
    with _CONFIG_CACHE_LOCK:
        cached = dict(_CONFIG_CACHE_VAL) if _CONFIG_CACHE_VAL is not None else None
        if cached is not None and now_m < _CONFIG_CACHE_EXP:
            return cached
        in_fail_cooldown = _CONFIG_LAST_FAIL_MONO > 0.0 and (now_m - _CONFIG_LAST_FAIL_MONO) < _CONFIG_FAIL_COOLDOWN
    if in_fail_cooldown:
        return cached if cached is not None else dict(DEFAULT_ACCEL_CONFIG)
    if cached is not None:
        _schedule_bg_config_refresh()
        return cached
    return await asyncio.to_thread(refresh_accel_config_from_db)


def head_cache_dir() -> Path:
    root = Path(settings.resolved_app_data_dir) / "stream_head_cache"
    root.mkdir(parents=True, exist_ok=True)
    return root


def make_head_cache_key(
    subpath: str = "",
    *,
    drive_key: str = "",
    fid: str = "",
    file_size: int = 0,
) -> str:
    """绑定 (drive_key, fid, size) 防同名/跨盘/换源串片；纯旧调用仅传 subpath 时向下兼容。"""
    dk = str(drive_key or "").strip().lower()
    clean_fid = str(fid or "").strip()
    if clean_fid.lower() == "unknown":
        clean_fid = ""
    sz = max(0, int(file_size or 0))
    if dk or clean_fid or sz > 0:
        identity = clean_fid or str(subpath or "").strip()
        raw = f"v2|{dk}|{identity}|{sz}"
    else:
        raw = str(subpath or "")
    return hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:32]


def _cache_key(subpath: str) -> str:
    return make_head_cache_key(subpath)


def _write_temp_bytes_no_lock(root: Path, data: bytes) -> Path:
    """将片头字节写入短隐藏随机临时文件（锁外执行，防阻塞其他读写）。"""
    tmp = root / f".strmtmp.{secrets.token_hex(6)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(tmp), flags, 0o644)
    fp = None
    try:
        fp = os.fdopen(fd, "wb")
    except Exception:
        try:
            os.close(fd)
        except OSError as close_exc:
            logger.debug("playback_accel close fd after fdopen failed: %s", close_exc)
        try:
            tmp.unlink(missing_ok=True)
        except OSError as unlink_exc:
            logger.debug("playback_accel cleanup tmp after fdopen failed: %s", unlink_exc)
        raise
    try:
        with fp:
            fp.write(data)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError as unlink_exc:
            logger.debug("playback_accel cleanup tmp failed: %s", unlink_exc)
        raise
    return tmp


def put_head_chunk(
    subpath: str = "",
    data: bytes = b"",
    *,
    max_total_mb: int = 512,
    drive_key: str = "",
    fid: str = "",
    file_size: int = 0,
) -> Path | None:
    """将片头字节原子落盘（锁外写临时文件，锁内二次核验大小 + os.replace + 淘汰，防并发 2MiB 覆盖 8MiB）。"""
    if not data:
        return None
    key = make_head_cache_key(subpath, drive_key=drive_key, fid=fid, file_size=file_size)
    root = head_cache_dir()
    dst = root / f"{key}.bin"
    # 快路径预检：若已落盘片头已不短于本次数据，跳过临时文件写盘
    try:
        if dst.exists() and dst.stat().st_size >= len(data):
            os.utime(dst, None)
            return dst
    except OSError as exc:
        logger.debug("playback_accel stat existing skipped key=%s err=%s", key, exc)

    tmp = _write_temp_bytes_no_lock(root, data)
    replaced = False
    try:
        with _CACHE_LOCK:
            try:
                if dst.exists() and dst.stat().st_size >= len(data):
                    os.utime(dst, None)
                    return dst
            except OSError as exc:
                logger.debug("playback_accel locked stat skipped key=%s err=%s", key, exc)
            os.replace(tmp, dst)
            replaced = True
            _evict_lru_locked(
                root,
                max_total_bytes=max(1, int(max_total_mb)) * 1024 * 1024,
                protect=dst,
            )
    finally:
        if not replaced:
            try:
                tmp.unlink(missing_ok=True)
            except OSError as unlink_exc:
                logger.debug("playback_accel cleanup unused tmp failed: %s", unlink_exc)
    return dst


def put_head_chunk_async(
    subpath: str = "",
    data: bytes = b"",
    *,
    max_total_mb: int = 512,
    drive_key: str = "",
    fid: str = "",
    file_size: int = 0,
) -> bool:
    """异步投递片头磁盘落盘（同键在途去重，绝不阻塞视频流式转发）。"""
    if not data:
        return False
    key = make_head_cache_key(subpath, drive_key=drive_key, fid=fid, file_size=file_size)
    with _CACHE_LOCK:
        if key in _INFLIGHT_WRITES:
            return False
        _INFLIGHT_WRITES.add(key)

    def _run_write() -> None:
        try:
            put_head_chunk(
                subpath,
                data,
                max_total_mb=max_total_mb,
                drive_key=drive_key,
                fid=fid,
                file_size=file_size,
            )
        except Exception as exc:
            logger.debug("playback_accel async write failed key=%s err=%s", key, exc)
        finally:
            with _CACHE_LOCK:
                _INFLIGHT_WRITES.discard(key)

    try:
        from app.services.background_jobs import background_job_manager

        submit_eph = getattr(background_job_manager, "submit_ephemeral", None)
        if callable(submit_eph):
            if submit_eph(_run_write, name=f"head-cache:{key[:8]}") is not None:
                return True
    except Exception as exc:
        logger.debug("playback_accel submit_ephemeral fallback sync: %s", exc)
    _run_write()
    return True


def get_head_chunk_slice(
    subpath: str = "",
    start: int = 0,
    end: int = 0,
    *,
    drive_key: str = "",
    fid: str = "",
    file_size: int = 0,
) -> bytes | None:
    """尝试从片头首段磁盘缓存命中指定 Range 字节切片 [start, end]（闭区间，锁外读盘）。"""
    global _HITS, _MISSES
    if start < 0 or end < start:
        return None
    key = make_head_cache_key(subpath, drive_key=drive_key, fid=fid, file_size=file_size)
    dst = head_cache_dir() / f"{key}.bin"
    chunk: bytes | None = None
    try:
        if dst.exists():
            with dst.open("rb") as fp:
                st_size = os.fstat(fp.fileno()).st_size
                if end < st_size:
                    fp.seek(start)
                    data = fp.read(end - start + 1)
                    if len(data) == (end - start + 1):
                        chunk = data
            if chunk is not None:
                try:
                    os.utime(dst, None)
                except OSError as utime_exc:
                    logger.debug("playback_accel utime skipped: %s", utime_exc)
    except OSError as exc:
        logger.debug("playback_accel read skipped key=%s err=%s", key, exc)
        chunk = None

    with _CACHE_LOCK:
        if chunk is not None:
            _HITS += 1
        else:
            _MISSES += 1
    return chunk


def get_head_chunk_prefix(
    subpath: str = "",
    start: int = 0,
    max_end: int = 0,
    *,
    drive_key: str = "",
    fid: str = "",
    file_size: int = 0,
    record_stats: bool = True,
) -> bytes | None:
    """尝试从片头磁盘缓存读取连续前缀 [start, min(max_end, st_size - 1)]（兼容 bytes=0- / 跨 2MiB 边界续传）。"""
    global _HITS, _MISSES
    if start < 0 or max_end < start:
        return None
    key = make_head_cache_key(subpath, drive_key=drive_key, fid=fid, file_size=file_size)
    dst = head_cache_dir() / f"{key}.bin"
    chunk: bytes | None = None
    try:
        if dst.exists():
            with dst.open("rb") as fp:
                st_size = os.fstat(fp.fileno()).st_size
                if start < st_size:
                    actual_end = min(int(max_end), st_size - 1)
                    want_len = actual_end - start + 1
                    if want_len > 0:
                        fp.seek(start)
                        data = fp.read(want_len)
                        if len(data) == want_len:
                            chunk = data
            if chunk is not None:
                try:
                    os.utime(dst, None)
                except OSError as utime_exc:
                    logger.debug("playback_accel prefix utime skipped: %s", utime_exc)
    except OSError as exc:
        logger.debug("playback_accel prefix read skipped key=%s err=%s", key, exc)
        chunk = None

    if record_stats:
        with _CACHE_LOCK:
            if chunk is not None:
                _HITS += 1
            else:
                _MISSES += 1
    return chunk


def _evict_lru_locked(root: Path, *, max_total_bytes: int, protect: Path | None = None) -> None:
    files = [p for p in root.glob("*.bin") if p.is_file()]
    file_stats: list[tuple[Path, int, float]] = []
    total = 0
    for p in files:
        try:
            st = p.stat()
            file_stats.append((p, int(st.st_size), float(st.st_mtime)))
            total += int(st.st_size)
        except OSError as exc:
            logger.debug("playback_accel stat during evict skipped: %s", exc)
    if total <= max_total_bytes:
        return
    file_stats.sort(key=lambda item: item[2])
    for p, sz, _ in file_stats:
        if total <= max_total_bytes:
            break
        if protect is not None and p == protect:
            continue
        try:
            p.unlink()
            total -= sz
        except OSError as exc:
            logger.debug("evict stream head cache file %s failed: %s", p, exc)


def get_cache_stats(db: Session | None = None) -> dict[str, Any]:
    root = head_cache_dir()
    files = [p for p in root.glob("*.bin") if p.is_file()]
    total_bytes = 0
    for p in files:
        try:
            total_bytes += p.stat().st_size
        except OSError as exc:
            logger.debug("playback_accel stats stat skipped: %s", exc)
    with _CACHE_LOCK:
        hits = _HITS
        misses = _MISSES
    total_req = hits + misses
    return {
        "config": load_accel_config(db) if db is not None else get_cached_accel_config_fast(),
        "files": len(files),
        "total_bytes": total_bytes,
        "cached_files": len(files),
        "cached_bytes": total_bytes,
        "cached_mb": round(total_bytes / (1024 * 1024), 2),
        "hits": hits,
        "misses": misses,
        "hit_rate": round(hits / total_req, 4) if total_req else 0.0,
        "cache_dir": str(root),
    }


def clear_head_cache() -> dict[str, Any]:
    global _HITS, _MISSES
    root = head_cache_dir()
    removed = 0
    freed = 0
    now = time.time()
    with _CACHE_LOCK:
        for p in root.glob("*.bin*"):
            if p.is_file():
                try:
                    freed += p.stat().st_size
                    p.unlink()
                    removed += 1
                except OSError as exc:
                    logger.debug("clear stream head cache file %s failed: %s", p, exc)
        # 仅清理陈旧（>60s）的 .strmtmp.* 残留，避免删掉并发在写临时文件
        for p in root.glob(".strmtmp.*"):
            if p.is_file():
                try:
                    st = p.stat()
                    if (now - float(st.st_mtime)) > 60.0:
                        freed += int(st.st_size)
                        p.unlink()
                        removed += 1
                except OSError as exc:
                    logger.debug("clear stale stream head tmp file %s failed: %s", p, exc)
        _HITS = 0
        _MISSES = 0
    return {"ok": True, "removed_files": removed, "freed_bytes": freed}
