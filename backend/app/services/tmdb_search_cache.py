"""TMDB 搜索缓存服务（`tmdb_search_cache`）：按 (language, media_type, query, year) 缓存搜索结果。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.session import isolated_short_session, sqlite_session_holds_write_lock
from app.models.tmdb_search_cache import TMDBSearchCache

logger = logging.getLogger(__name__)

DEFAULT_SEARCH_TTL_HOURS = 24


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _norm_key(language: str, media_type: str, query: str, year: str | None) -> tuple[str, str, str, str]:
    return (
        str(language or "zh-CN").strip() or "zh-CN",
        str(media_type or "multi").strip().lower() or "multi",
        str(query or "").strip().lower()[:255],
        str(year or "").strip()[:16],
    )


def get_cached_search(
    db: Session,
    *,
    language: str,
    media_type: str,
    query: str,
    year: str | None = None,
) -> list[dict[str, Any]] | None:
    lang, mt, q, y = _norm_key(language, media_type, query, year)
    if not q:
        return None
    row_id: int | None = None
    parsed: list[dict[str, Any]] | None = None
    try:
        with isolated_short_session(db) as rdb:
            row = rdb.scalars(
                select(TMDBSearchCache).where(
                    TMDBSearchCache.language == lang,
                    TMDBSearchCache.media_type == mt,
                    TMDBSearchCache.query == q,
                    TMDBSearchCache.year == y,
                )
            ).first()
            if row is None:
                return None
            now = _now()
            exp = row.expires_at
            if exp is not None:
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                if exp <= now:
                    return None
            try:
                raw_parsed = json.loads(row.results_json or "[]")
            except (TypeError, ValueError) as _exc:
                logger.debug("handled exception at services/tmdb_search_cache.py:60: %s", _exc)
                return None
            if not isinstance(raw_parsed, list) or not raw_parsed:
                return None
            parsed = raw_parsed
            row_id = int(row.id)
    except SQLAlchemyError as exc:
        logger.debug("tmdb_search_cache read skipped q=%r: %s", q, exc)
        return None

    if row_id is not None and not sqlite_session_holds_write_lock(db):
        try:
            with isolated_short_session(db) as wdb:
                wdb.execute(
                    update(TMDBSearchCache)
                    .where(TMDBSearchCache.id == row_id)
                    .values(hit_count=func.coalesce(TMDBSearchCache.hit_count, 0) + 1)
                )
                wdb.commit()
        except SQLAlchemyError as exc:
            logger.debug("tmdb_search_cache hit_count write skipped q=%r: %s", q, exc)
    return parsed


def put_cached_search(
    db: Session,
    *,
    language: str,
    media_type: str,
    query: str,
    year: str | None = None,
    results: list[dict[str, Any]],
    ttl_hours: int = DEFAULT_SEARCH_TTL_HOURS,
) -> TMDBSearchCache | None:
    lang, mt, q, y = _norm_key(language, media_type, query, year)
    if not q or not results:
        # F-04: 空结果绝不写入 24h DB 持久负缓存（防反代异常或新剧刚上架锁死 24 小时）
        return None
    if sqlite_session_holds_write_lock(db):
        logger.debug("tmdb_search_cache put skipped (caller holds sqlite write lock) q=%r", q)
        return None
    now = _now()
    expires_at = now + timedelta(hours=max(1, int(ttl_hours)))
    payload = json.dumps(results, ensure_ascii=False)
    try:
        with isolated_short_session(db) as wdb:
            row = wdb.scalars(
                select(TMDBSearchCache).where(
                    TMDBSearchCache.language == lang,
                    TMDBSearchCache.media_type == mt,
                    TMDBSearchCache.query == q,
                    TMDBSearchCache.year == y,
                )
            ).first()
            if row is None:
                row = TMDBSearchCache(
                    language=lang,
                    media_type=mt,
                    query=q,
                    year=y,
                    results_json=payload,
                    hit_count=0,
                    fetched_at=now,
                    expires_at=expires_at,
                )
                wdb.add(row)
            else:
                row.results_json = payload
                row.fetched_at = now
                row.expires_at = expires_at
            wdb.commit()
            wdb.expunge(row)
            return row
    except SQLAlchemyError as exc:
        logger.debug("tmdb_search_cache put skipped q=%r: %s", q, exc)
        return None


def purge_expired_search_cache(db: Session, *, purge_all: bool = False) -> int:
    if purge_all:
        res = db.execute(delete(TMDBSearchCache))
    else:
        res = db.execute(delete(TMDBSearchCache).where(TMDBSearchCache.expires_at <= _now()))
    return int(getattr(res, "rowcount", 0) or 0)


def get_search_cache_stats(db: Session) -> dict[str, int]:
    total = int(db.execute(select(func.count()).select_from(TMDBSearchCache)).scalar() or 0)
    total_hits = int(db.execute(select(func.coalesce(func.sum(TMDBSearchCache.hit_count), 0))).scalar() or 0)
    expired = int(
        db.execute(select(func.count()).select_from(TMDBSearchCache).where(TMDBSearchCache.expires_at <= _now())).scalar() or 0
    )
    return {"total": total, "active": max(0, total - expired), "expired": expired, "total_hits": total_hits}
