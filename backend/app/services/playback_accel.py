"""F-054 播放加速（路线 D 片头首段 LRU 缓存 + 加速参数管理，不依赖 dl302 源码）。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import threading
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.settings import settings
from app.models.system_config import SystemConfig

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
    row = db.scalars(select(SystemConfig).where(SystemConfig.config_key == ACCEL_CONFIG_KEY)).first()
    parsed: dict[str, Any] = {}
    if row is not None and row.config_json:
        try:
            obj = json.loads(row.config_json)
            if isinstance(obj, dict):
                parsed = obj
        except Exception:
            parsed = {}
    return _normalize_accel_config(parsed)


def save_accel_config(db: Session, patch: dict[str, Any]) -> dict[str, Any]:
    current = load_accel_config(db)
    merged = {**current, **{k: v for k, v in patch.items() if v is not None}}
    cfg = _normalize_accel_config(merged)
    row = db.scalars(select(SystemConfig).where(SystemConfig.config_key == ACCEL_CONFIG_KEY)).first()
    payload = json.dumps(cfg, ensure_ascii=False)
    if row is None:
        db.add(SystemConfig(config_key=ACCEL_CONFIG_KEY, config_json=payload))
    else:
        row.config_json = payload
    db.flush()
    return cfg


def head_cache_dir() -> Path:
    root = Path(settings.resolved_app_data_dir) / "stream_head_cache"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _cache_key(subpath: str) -> str:
    return hashlib.sha256(str(subpath or "").encode("utf-8")).hexdigest()[:32]


def put_head_chunk(subpath: str, data: bytes, *, max_total_mb: int = 512) -> Path | None:
    if not data:
        return None
    key = _cache_key(subpath)
    root = head_cache_dir()
    dst = root / f"{key}.bin"
    tmp = root / f"{key}.bin.tmp"
    with _CACHE_LOCK:
        tmp.write_bytes(data)
        os.replace(tmp, dst)
        _evict_lru_locked(root, max_total_bytes=max(1, int(max_total_mb)) * 1024 * 1024)
    return dst


def get_head_chunk_slice(subpath: str, start: int, end: int) -> bytes | None:
    """尝试从片头首段缓存命中指定 Range 字节切片 [start, end]（闭区间）。"""
    global _HITS, _MISSES
    if start < 0 or end < start:
        return None
    dst = head_cache_dir() / f"{_cache_key(subpath)}.bin"
    with _CACHE_LOCK:
        if not dst.exists():
            _MISSES += 1
            return None
        size = dst.stat().st_size
        if end >= size:
            _MISSES += 1
            return None
        os.utime(dst, None)
        with dst.open("rb") as fp:
            fp.seek(start)
            chunk = fp.read(end - start + 1)
        _HITS += 1
        return chunk


def _evict_lru_locked(root: Path, *, max_total_bytes: int) -> None:
    files = [p for p in root.glob("*.bin") if p.is_file()]
    total = sum(p.stat().st_size for p in files)
    if total <= max_total_bytes:
        return
    files.sort(key=lambda p: p.stat().st_mtime)
    for p in files:
        if total <= max_total_bytes:
            break
        sz = p.stat().st_size
        try:
            p.unlink()
            total -= sz
        except OSError:
            pass


def get_cache_stats(db: Session | None = None) -> dict[str, Any]:
    root = head_cache_dir()
    files = [p for p in root.glob("*.bin") if p.is_file()]
    total_bytes = sum(p.stat().st_size for p in files)
    with _CACHE_LOCK:
        hits = _HITS
        misses = _MISSES
    total_req = hits + misses
    return {
        "config": load_accel_config(db) if db is not None else dict(DEFAULT_ACCEL_CONFIG),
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
    with _CACHE_LOCK:
        for p in root.glob("*.bin*"):
            if p.is_file():
                try:
                    freed += p.stat().st_size
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
        _HITS = 0
        _MISSES = 0
    return {"ok": True, "removed_files": removed, "freed_bytes": freed}
