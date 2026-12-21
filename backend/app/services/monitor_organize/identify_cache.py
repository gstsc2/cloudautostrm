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
import os
import threading
import time
from typing import Any

from sqlalchemy import delete, func, select, update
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
# (engine_id, cache_key) -> (expires_mono, entry_dict, payload_dict)
_MEM_CACHE: OrderedDict[tuple[str, str], tuple[float, dict[str, Any], dict[str, Any]]] = OrderedDict()

_HITS_FLUSH_INTERVAL_S = 60.0
_HITS_LOCK = threading.Lock()
# (engine_id, cache_key) -> (engine_bind, pending_delta)
_PENDING_HITS: dict[tuple[str, str], tuple[Any, int]] = {}
_LAST_HITS_FLUSH_MONO: float = 0.0
_HITS_FLUSH_INFLIGHT: bool = False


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


def _resolve_engine_id(db: Session | None) -> str:
    if db is None:
        return ""
    try:
        bind = db.get_bind()
    except Exception:
        return f"session:{id(db)}"
    if bind is None:
        return f"session:{id(db)}"
    engine = getattr(bind, "engine", bind)
    url = getattr(engine, "url", None)
    url_str = str(url) if url is not None else ""
    return f"{url_str}#{id(engine)}" if url_str else str(id(engine))


def _resolve_engine_bind(db: Session | None) -> Any:
    if db is None:
        return None
    try:
        bind = db.get_bind()
    except Exception as exc:
        logger.debug("resolve_engine_bind get_bind failed: %s", exc)
        return None
    if bind is None:
        return None
    return getattr(bind, "engine", bind)


def clear_memory_cache() -> None:
    """清空进程内识别缓存与待刷盘命中计数桶（清理缓存或单测隔离时调用）。"""
    global _LAST_HITS_FLUSH_MONO, _HITS_FLUSH_INFLIGHT
    with _MEM_LOCK:
        _MEM_CACHE.clear()
    with _HITS_LOCK:
        _PENDING_HITS.clear()
        _LAST_HITS_FLUSH_MONO = 0.0
        _HITS_FLUSH_INFLIGHT = False


def _mem_get(engine_or_key: str, cache_key: str | None = None) -> tuple[dict[str, Any], dict[str, Any]] | None:
    now_mono = time.monotonic()
    with _MEM_LOCK:
        if cache_key is None:
            target_ck = str(engine_or_key or "")
            full_key: tuple[str, str] | None = None
            for k in reversed(_MEM_CACHE):
                if k[1] == target_ck:
                    full_key = k
                    break
            if full_key is None:
                return None
        else:
            full_key = (str(engine_or_key or ""), str(cache_key))
        entry = _MEM_CACHE.get(full_key)
        if entry is None:
            return None
        expires_mono, meta, payload = entry
        if now_mono >= expires_mono:
            _MEM_CACHE.pop(full_key, None)
            return None
        _MEM_CACHE.move_to_end(full_key)
        import copy

        return copy.deepcopy(meta), copy.deepcopy(payload)


def _mem_set(
    engine_id: str,
    cache_key: str,
    meta: dict[str, Any],
    payload: dict[str, Any],
    *,
    ttl_seconds: float,
) -> None:
    if not cache_key or ttl_seconds <= 0:
        return
    import copy

    full_key = (str(engine_id or ""), str(cache_key))
    expires_mono = time.monotonic() + float(ttl_seconds)
    meta_copy = copy.deepcopy(meta)
    payload_copy = copy.deepcopy(payload)
    with _MEM_LOCK:
        _MEM_CACHE[full_key] = (expires_mono, meta_copy, payload_copy)
        _MEM_CACHE.move_to_end(full_key)
        while len(_MEM_CACHE) > _MEM_MAXSIZE:
            _MEM_CACHE.popitem(last=False)


def _record_pending_hit(db: Session, engine_id: str, cache_key: str) -> None:
    global _LAST_HITS_FLUSH_MONO, _HITS_FLUSH_INFLIGHT
    engine_bind = _resolve_engine_bind(db)
    now_mono = time.monotonic()
    should_schedule = False
    with _HITS_LOCK:
        bucket_key = (engine_id, cache_key)
        prev_bind, prev_cnt = _PENDING_HITS.get(bucket_key, (engine_bind, 0))
        _PENDING_HITS[bucket_key] = (engine_bind or prev_bind, int(prev_cnt) + 1)
        if os.getenv("XXM_TESTING") != "1" and not os.environ.get("PYTEST_CURRENT_TEST"):
            if _LAST_HITS_FLUSH_MONO <= 0.0:
                _LAST_HITS_FLUSH_MONO = now_mono
            elif (now_mono - _LAST_HITS_FLUSH_MONO) >= _HITS_FLUSH_INTERVAL_S and not _HITS_FLUSH_INFLIGHT:
                _HITS_FLUSH_INFLIGHT = True
                should_schedule = True
    if should_schedule:
        try:
            from app.services.background_jobs import background_job_manager

            background_job_manager.submit_ephemeral(
                flush_pending_identify_hits,
                name="identify-cache-hits-flush",
            )
        except Exception as exc:
            logger.debug("identify_cache 异步 flush hits 调度跳过: %s", exc)
            with _HITS_LOCK:
                _HITS_FLUSH_INFLIGHT = False


def flush_pending_identify_hits() -> int:
    """将内存中累积的 identify_cache hits 增量按引擎单事务批量刷盘。"""
    global _LAST_HITS_FLUSH_MONO, _HITS_FLUSH_INFLIGHT
    with _HITS_LOCK:
        pending = dict(_PENDING_HITS)
        _PENDING_HITS.clear()
        _LAST_HITS_FLUSH_MONO = time.monotonic()
        _HITS_FLUSH_INFLIGHT = False
    if not pending:
        return 0

    by_engine: dict[int, tuple[Any, list[tuple[str, int]]]] = {}
    for (_eid, ck), (engine_bind, delta) in pending.items():
        if engine_bind is None or delta <= 0:
            continue
        bid = id(engine_bind)
        if bid not in by_engine:
            by_engine[bid] = (engine_bind, [])
        by_engine[bid][1].append((ck, int(delta)))

    flushed = 0
    for engine_bind, items in by_engine.values():
        try:
            with Session(bind=engine_bind, expire_on_commit=False) as wdb:
                for ck, delta in items:
                    wdb.execute(
                        update(IdentifyCache)
                        .where(IdentifyCache.cache_key == ck)
                        .values(hits=func.coalesce(IdentifyCache.hits, 0) + delta)
                    )
                    flushed += delta
                wdb.commit()
        except Exception as exc:
            logger.debug("identify_cache 批量刷盘 hits 跳过: %s", exc)
    return flushed


def normalize_cache_title(title: str) -> str:
    """复用 identify.clean_tokens 归一标题，用于构造稳定的缓存键。"""
    from app.services.monitor_organize.identify import clean_tokens, tokenize

    raw = str(title or "").strip()
    if not raw:
        return ""
    tokens = clean_tokens(tokenize(raw))
    cleaned = " ".join(tokens).strip().lower()
    return cleaned or raw.lower()


def _hash_identify_cache_key(
    norm_title: str,
    media_type: str | None = None,
    year: int | None = None,
    season: int | None = None,
) -> str:
    mt = str(media_type or "").strip().lower()
    year_part = str(year) if year is not None else ""
    season_part = str(season) if season is not None else ""
    raw = f"{norm_title}|{mt}|{year_part}|{season_part}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def build_identify_cache_key(
    *,
    title: str,
    media_type: str | None = None,
    year: int | None = None,
    season: int | None = None,
) -> str:
    return _hash_identify_cache_key(
        normalize_cache_title(title),
        media_type=media_type,
        year=year,
        season=season,
    )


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
    """按 (engine_id, cache_key) 先查进程内存（0 DB 连接）再查 DB；命中仅累计内存 hits 桶由后台每 60s 批量刷盘。"""
    eff_ttl = get_cache_ttl_days() if ttl_days is None else max(0, int(ttl_days))
    if db is None or eff_ttl <= 0 or not cache_key:
        return None

    engine_id = _resolve_engine_id(db)

    # 1. 优先命中进程内存缓存（按 engine_id 隔离，0 DB 连接 / 0 fsync）
    mem_hit = _mem_get(engine_id, cache_key)
    if mem_hit is not None:
        meta, payload = mem_hit
        _record_pending_hit(db, engine_id, cache_key)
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

    _record_pending_hit(db, engine_id, cache_key)
    next_hits = int(row.hits or 0) + 1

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
    _mem_set(engine_id, cache_key, meta, payload, ttl_seconds=remaining_s)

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
            _resolve_engine_id(db),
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
    db_hits = int(db.scalar(select(func.coalesce(func.sum(IdentifyCache.hits), 0))) or 0)
    cur_engine_id = _resolve_engine_id(db)
    with _HITS_LOCK:
        pending_hits = sum(
            int(cnt)
            for (eid, _ck), (_bind, cnt) in _PENDING_HITS.items()
            if eid == cur_engine_id
        )
    total_hits = db_hits + pending_hits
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


def invalidate_identify_cache_by_tmdb_or_titles(
    db: Session | None,
    *,
    tmdb_id: str | int | None = None,
    titles: list[str] | tuple[str, ...] = (),
) -> int:
    """按 tmdb_id 或标题族批量删除 identify_cache DB 行，并清空进程内存缓存（[P1-4]）。"""
    deleted = 0
    if db is not None:
        tid_str = str(tmdb_id).strip() if tmdb_id not in (None, "") else ""
        clean_titles = [str(t or "").strip() for t in (titles or ()) if str(t or "").strip()]
        norm_titles = {normalize_cache_title(t) for t in clean_titles} - {""}
        try:
            if tid_str:
                res = db.execute(delete(IdentifyCache).where(IdentifyCache.tmdb_id == tid_str))
                deleted += int(res.rowcount or 0)
            if clean_titles or norm_titles:
                rows = db.execute(
                    select(
                        IdentifyCache.id,
                        IdentifyCache.cache_key,
                        IdentifyCache.title,
                        IdentifyCache.media_type,
                        IdentifyCache.year,
                        IdentifyCache.season,
                    )
                ).all()
                # [P1-2]: 派生输入别名对应的 cache_key 集合（含常见 (media_type, year=None, season=None/1) 及库内实际 year/season 组合），
                # 确保即使无 old_tmdb_id 且 IdentifyCache.title 为错译名也能精准清库
                combos: set[tuple[str, int | None, int | None]] = {
                    (mt, None, sn) for mt in ("", "tv", "movie") for sn in (None, 1)
                }
                for _rid, _rck, _rtitle, rmt, ryr, rsn in rows:
                    rmt_s = str(rmt or "").strip().lower()
                    for mt in (rmt_s, "", "tv", "movie"):
                        combos.add((mt, ryr, rsn))
                        combos.add((mt, None, rsn))
                        combos.add((mt, ryr, None))
                derived_keys: set[str] = set()
                for nt in norm_titles:
                    for mt, yr, sn in combos:
                        derived_keys.add(_hash_identify_cache_key(nt, media_type=mt, year=yr, season=sn))
                hit_ids = [
                    int(rid)
                    for rid, rck, rtitle, _rmt, _ryr, _rsn in rows
                    if str(rck or "") in derived_keys
                    or str(rtitle or "").strip() in clean_titles
                    or normalize_cache_title(str(rtitle or "")) in norm_titles
                ]
                if hit_ids:
                    res2 = db.execute(delete(IdentifyCache).where(IdentifyCache.id.in_(hit_ids)))
                    deleted += int(res2.rowcount or 0)
            if deleted > 0:
                db.flush()
        except Exception as exc:
            logger.debug("invalidate_identify_cache_by_tmdb_or_titles skipped: %s", exc)
    clear_memory_cache()
    if db is not None and db.in_transaction():
        from app.db.session import after_session_commit

        after_session_commit(db, clear_memory_cache)
    return deleted


__all__ = [
    "IdentifyCacheHit",
    "build_identify_cache_key",
    "clear_memory_cache",
    "flush_pending_identify_hits",
    "get_cache_ttl_days",
    "get_identify_cache_stats",
    "invalidate_identify_cache_by_tmdb_or_titles",
    "lookup_identify_cache",
    "normalize_cache_title",
    "purge_identify_cache",
    "save_identify_cache",
]
