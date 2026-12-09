"""F-046 / F-145: TMDB 识别缓存（内存 + 数据库双层读写 / TTL 校验 / 统计 / 清理）。

规则：
1. `cache_key = sha1(f"{归一标题}|{media_type}|{year or ''}|{season or ''}")`，
   归一标题复用 `identify._clean_tokens(identify._tokenize(title))`；
2. 仅在 `stage == "tmdb"` 且存在有效 `tmdb_id` 时写缓存（AI / 规则兜底绝不写缓存）；
3. 命中后还原 `title/year/tmdb_id/media_type/stage/confidence` 与 `details/candidates/no_year_ambiguous`，
   保证缓存命中与未命中生成的 `target_dir` 完全一致，并标注来源 `source="memory"|"db"`；
4. TTL 由 `IDENTIFY_CACHE_DAYS` 控制（默认 90 天，`0` 关闭缓存）。
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import threading
import time
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.settings import get_settings
from app.db.session import isolated_short_session, sqlite_session_holds_write_lock
from app.models.identify_cache import IdentifyCache

logger = logging.getLogger(__name__)

_STATS_LOCK = threading.Lock()
_SESSION_STATS: dict[str, int] = {
    "hits": 0,
    "misses": 0,
}

_MEM_MAXSIZE = 1024
_MEM_LOCK = threading.Lock()
# cache_key -> (expires_mono, entry_dict, payload_dict)
_MEM_CACHE: OrderedDict[str, tuple[float, dict[str, Any], dict[str, Any]]] = OrderedDict()


@dataclass(slots=True)
class IdentifyCacheHit:
    media_type: str
    title: str
    year: int | None
    tmdb_id: str
    season: int | None
    stage: str
    confidence: float
    payload: dict[str, Any]
    source: str  # "memory" | "db"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def clear_memory_cache() -> None:
    """清空进程内识别缓存（清理缓存或单测隔离时调用）。"""
    with _MEM_LOCK:
        _MEM_CACHE.clear()


def _mem_get(cache_key: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
    now_mono = time.monotonic()
    with _MEM_LOCK:
        entry = _MEM_CACHE.get(cache_key)
        if entry is None:
            return None
        expires_mono, meta, payload = entry
        if now_mono >= expires_mono:
            _MEM_CACHE.pop(cache_key, None)
            return None
        _MEM_CACHE.move_to_end(cache_key)
        return dict(meta), dict(payload)


def _mem_set(cache_key: str, meta: dict[str, Any], payload: dict[str, Any], *, ttl_seconds: float) -> None:
    if not cache_key or ttl_seconds <= 0:
        return
    expires_mono = time.monotonic() + float(ttl_seconds)
    with _MEM_LOCK:
        _MEM_CACHE[cache_key] = (expires_mono, dict(meta), dict(payload))
        _MEM_CACHE.move_to_end(cache_key)
        while len(_MEM_CACHE) > _MEM_MAXSIZE:
            _MEM_CACHE.popitem(last=False)


def normalize_cache_title(title: str) -> str:
    """复用 identify.clean_tokens 归一标题，用于构造稳定的缓存键。"""
    from app.services.monitor_organize.identify import clean_tokens, tokenize

    raw = str(title or "").strip()
    if not raw:
        return ""
    tokens = clean_tokens(tokenize(raw))
    cleaned = " ".join(tokens).strip().lower()
    return cleaned or raw.lower()


def build_identify_cache_key(
    *,
    title: str,
    media_type: str | None = None,
    year: int | None = None,
    season: int | None = None,
) -> str:
    norm_title = normalize_cache_title(title)
    mt = str(media_type or "").strip().lower()
    year_part = str(year) if year is not None else ""
    season_part = str(season) if season is not None else ""
    raw = f"{norm_title}|{mt}|{year_part}|{season_part}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def get_cache_ttl_days() -> int:
    try:
        return max(0, int(get_settings().identify_cache_days))
    except Exception:
        return 90


def lookup_identify_cache(
    db: Session | None,
    *,
    cache_key: str,
    ttl_days: int | None = None,
) -> IdentifyCacheHit | None:
    """按 cache_key 先查进程内存再查 DB；仅返回未过期且 stage=='tmdb' 的命中，命中则通过独立短会话递增 hits。"""
    eff_ttl = get_cache_ttl_days() if ttl_days is None else max(0, int(ttl_days))
    if db is None or eff_ttl <= 0 or not cache_key:
        return None

    # 1. 优先命中进程内存缓存，同时通过独立只读短会话核验 DB 仍存在该记录（防跨库测试串库）；
    #    遇锁错或临时 DB 异常时保留有效内存缓存，绝不误删，并绝不在调用方 Session 上做 begin_nested()
    mem_hit = _mem_get(cache_key)
    if mem_hit is not None:
        meta, payload = mem_hit
        row_id: int | None = None
        db_check_ok = False
        try:
            with isolated_short_session(db) as rdb:
                found_id = rdb.scalar(select(IdentifyCache.id).where(IdentifyCache.cache_key == cache_key))
                row_id = int(found_id) if found_id is not None else None
                db_check_ok = True
        except SQLAlchemyError as exc:
            logger.debug("identify_cache 内存命中核验跳过(保留内存缓存) key=%s: %s", cache_key[:10], exc)
            row_id = -1  # 锁错/瞬时 DB 错：不剔除有效内存缓存

        if not db_check_ok or row_id is not None:
            if db_check_ok and row_id is not None and row_id > 0 and not sqlite_session_holds_write_lock(db):
                try:
                    with isolated_short_session(db) as wdb:
                        wdb.execute(
                            update(IdentifyCache)
                            .where(IdentifyCache.id == row_id)
                            .values(hits=func.coalesce(IdentifyCache.hits, 0) + 1)
                        )
                        wdb.commit()
                except SQLAlchemyError as exc:
                    logger.debug("identify_cache 内存命中回写 hits 跳过 key=%s: %s", cache_key[:10], exc)
            with _STATS_LOCK:
                _SESSION_STATS["hits"] += 1
            logger.info(
                "identify_cache 命中(memory) key=%s title=%s tmdb_id=%s",
                cache_key[:10],
                meta.get("title"),
                meta.get("tmdb_id"),
            )
            return IdentifyCacheHit(
                media_type=str(meta.get("media_type") or ""),
                title=str(meta.get("title") or ""),
                year=meta.get("year"),
                tmdb_id=str(meta.get("tmdb_id") or ""),
                season=meta.get("season"),
                stage="tmdb",
                confidence=float(meta.get("confidence") or 0.0),
                payload=payload,
                source="memory",
            )
        # DB 确认已不存在该行（已清理或位于不同测试库），剔除内存条目后回落 DB 查询
        with _MEM_LOCK:
            _MEM_CACHE.pop(cache_key, None)

    # 2. 数据库持久层查询（独立短会话，绝不触碰调用方事务）
    row: IdentifyCache | None = None
    try:
        with isolated_short_session(db) as rdb:
            row = rdb.scalars(select(IdentifyCache).where(IdentifyCache.cache_key == cache_key)).first()
            if row is not None:
                rdb.expunge(row)
    except Exception as exc:
        logger.warning("identify_cache 查询失败 key=%s: %s", cache_key[:10], exc)
        return None

    if row is None or row.stage != "tmdb" or not (row.tmdb_id or "").strip():
        with _STATS_LOCK:
            _SESSION_STATS["misses"] += 1
        return None

    now_utc = _utcnow()
    cutoff = now_utc - timedelta(days=eff_ttl)
    updated_at = _as_utc(row.updated_at) or _as_utc(row.created_at)
    if updated_at is not None and updated_at < cutoff:
        with _STATS_LOCK:
            _SESSION_STATS["misses"] += 1
        return None

    payload: dict[str, Any] = {}
    if row.payload_json:
        try:
            parsed = json.loads(row.payload_json)
            if isinstance(parsed, dict):
                payload = parsed
        except Exception as exc:
            logger.warning("identify_cache payload 解析失败 key=%s: %s", cache_key[:10], exc)
            payload = {}

    next_hits = int(row.hits or 0) + 1
    if not sqlite_session_holds_write_lock(db):
        try:
            with isolated_short_session(db) as wdb:
                wdb.execute(
                    update(IdentifyCache)
                    .where(IdentifyCache.id == int(row.id))
                    .values(hits=func.coalesce(IdentifyCache.hits, 0) + 1)
                )
                wdb.commit()
        except SQLAlchemyError as exc:
            logger.debug("identify_cache 更新 hits 跳过 key=%s: %s", cache_key[:10], exc)

    remaining_s = float(eff_ttl * 86400)
    if updated_at is not None:
        remaining_s = max(1.0, (updated_at + timedelta(days=eff_ttl) - now_utc).total_seconds())
    meta = {
        "media_type": str(row.media_type or ""),
        "title": str(row.title or ""),
        "year": row.year,
        "tmdb_id": str(row.tmdb_id or ""),
        "season": row.season,
        "confidence": float(row.confidence or 0.0),
    }
    _mem_set(cache_key, meta, payload, ttl_seconds=remaining_s)

    with _STATS_LOCK:
        _SESSION_STATS["hits"] += 1

    logger.info(
        "identify_cache 命中(db) key=%s title=%s tmdb_id=%s hits=%s",
        cache_key[:10],
        row.title,
        row.tmdb_id,
        next_hits,
    )
    return IdentifyCacheHit(
        media_type=meta["media_type"],
        title=meta["title"],
        year=meta["year"],
        tmdb_id=meta["tmdb_id"],
        season=meta["season"],
        stage="tmdb",
        confidence=meta["confidence"],
        payload=payload,
        source="db",
    )


def save_identify_cache(
    db: Session | None,
    *,
    cache_key: str,
    media_type: str,
    title: str,
    year: int | None,
    tmdb_id: str | None,
    season: int | None,
    stage: str,
    confidence: float,
    payload: dict[str, Any] | None = None,
    ttl_days: int | None = None,
) -> IdentifyCache | None:
    """写入或刷新缓存：仅接受 stage == 'tmdb' 且 tmdb_id 非空的结果；通过独立短会话原子提交成功后再写内存层。"""
    eff_ttl = get_cache_ttl_days() if ttl_days is None else max(0, int(ttl_days))
    if db is None or eff_ttl <= 0 or not cache_key:
        return None
    if stage != "tmdb" or not str(tmdb_id or "").strip():
        return None
    if sqlite_session_holds_write_lock(db):
        logger.debug("identify_cache 写入跳过（调用方持有 SQLite 写锁）key=%s", cache_key[:10])
        return None

    now = _utcnow()
    payload_dict = dict(payload or {})
    encoded_payload = json.dumps(payload_dict, ensure_ascii=False, default=str) if payload is not None else None
    try:
        with isolated_short_session(db) as wdb:
            row = wdb.scalars(select(IdentifyCache).where(IdentifyCache.cache_key == cache_key)).first()
            if row is None:
                row = IdentifyCache(
                    cache_key=cache_key,
                    media_type=str(media_type or "")[:16],
                    title=str(title or "")[:255],
                    year=year,
                    tmdb_id=str(tmdb_id)[:64],
                    season=season,
                    stage="tmdb",
                    confidence=float(confidence or 0.0),
                    payload_json=encoded_payload,
                    hits=0,
                    created_at=now,
                    updated_at=now,
                )
                wdb.add(row)
            else:
                row.media_type = str(media_type or "")[:16]
                row.title = str(title or "")[:255]
                row.year = year
                row.tmdb_id = str(tmdb_id)[:64]
                row.season = season
                row.stage = "tmdb"
                row.confidence = float(confidence or 0.0)
                row.payload_json = encoded_payload
                row.updated_at = now
            wdb.commit()
            wdb.expunge(row)
        _mem_set(
            cache_key,
            {
                "media_type": str(media_type or "")[:16],
                "title": str(title or "")[:255],
                "year": year,
                "tmdb_id": str(tmdb_id)[:64],
                "season": season,
                "confidence": float(confidence or 0.0),
            },
            payload_dict,
            ttl_seconds=float(eff_ttl * 86400),
        )
        return row
    except Exception as exc:
        logger.warning("identify_cache 写入失败 key=%s: %s", cache_key[:10], exc)
        return None


def get_identify_cache_stats(db: Session) -> dict[str, Any]:
    """返回缓存总数、总命中数、命中率与最早一条时间。"""
    total = int(db.scalar(select(func.count(IdentifyCache.id))) or 0)
    total_hits = int(db.scalar(select(func.coalesce(func.sum(IdentifyCache.hits), 0))) or 0)
    oldest_at = db.scalar(select(func.min(IdentifyCache.created_at)))
    denom = total + total_hits
    hit_rate = round(total_hits / denom, 4) if denom > 0 else 0.0
    with _STATS_LOCK:
        session_hits = int(_SESSION_STATS["hits"])
        session_misses = int(_SESSION_STATS["misses"])
    return {
        "total": total,
        "total_hits": total_hits,
        "hit_rate": hit_rate,
        "oldest_at": oldest_at,
        "ttl_days": get_cache_ttl_days(),
        "session_hits": session_hits,
        "session_misses": session_misses,
    }


def purge_identify_cache(db: Session, *, older_than_days: int = 90) -> dict[str, Any]:
    """按天数清理过期缓存（older_than_days<=0 时清空全部），幂等并同步清空内存层。"""
    days = max(0, int(older_than_days))
    if days <= 0:
        res = db.execute(delete(IdentifyCache))
    else:
        cutoff = _utcnow() - timedelta(days=days)
        res = db.execute(delete(IdentifyCache).where(IdentifyCache.updated_at < cutoff))
    deleted = int(res.rowcount or 0)
    db.flush()
    clear_memory_cache()
    remaining = int(db.scalar(select(func.count(IdentifyCache.id))) or 0)
    return {
        "deleted": deleted,
        "remaining": remaining,
        "older_than_days": days,
    }


__all__ = [
    "IdentifyCacheHit",
    "build_identify_cache_key",
    "clear_memory_cache",
    "get_cache_ttl_days",
    "get_identify_cache_stats",
    "lookup_identify_cache",
    "normalize_cache_title",
    "purge_identify_cache",
    "save_identify_cache",
]
