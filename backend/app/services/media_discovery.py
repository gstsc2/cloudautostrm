from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
import logging
import threading
from typing import Any, Literal

from cachetools import TTLCache
from sqlalchemy.orm import Session

from app.services.tmdb_cache import get_tmdb_detail_cached
from app.services.tmdb_search_cache import get_cached_search, put_cached_search
from app.services.tmdb_settings import get_or_create_tmdb_setting, get_tmdb_runtime_config
from app.thirdparty.douban_client import DoubanClient
from app.thirdparty.tmdb_client import TMDBClient

logger = logging.getLogger(__name__)


_douban_client = DoubanClient()
_match_cache: TTLCache[tuple[str, str, str], dict[str, Any] | None] = TTLCache(maxsize=5000, ttl=60 * 60 * 12)
_tmdb_discover_cache: TTLCache[tuple[Any, ...], tuple[list[dict[str, Any]], int, int, int, dict[str, Any]]] = TTLCache(
    maxsize=512, ttl=30 * 60
)
_executor_lock = threading.Lock()
_executor = ThreadPoolExecutor(max_workers=6)


def _get_discovery_executor() -> ThreadPoolExecutor:
    global _executor
    with _executor_lock:
        if _executor is None or getattr(_executor, "_shutdown", False):
            _executor = ThreadPoolExecutor(max_workers=6)
        return _executor


def shutdown_media_discovery_executor(*, wait: bool = False) -> None:
    """服务退出时优雅关闭媒体发现匹配线程池（幂等，关后提交自动懒重建）。"""
    global _executor
    with _executor_lock:
        pool = _executor
        _executor = None  # type: ignore[assignment]
    if pool is not None:
        pool.shutdown(wait=wait, cancel_futures=True)


MediaType = Literal["movie", "tv"]


def list_douban_categories() -> list[dict[str, Any]]:
    raw = _douban_client.get_categories()
    out: list[dict[str, Any]] = []
    for key, item in raw.items():
        out.append(
            {
                "key": key,
                "label": item.get("label"),
                "media_type": item.get("media_type"),
                "subs": [{"key": x, "label": x} for x in (item.get("subs") or [])],
            }
        )
    return out


def _get_media_type(main_category: str) -> MediaType:
    if main_category.startswith("movie_"):
        return "movie"
    return "tv"


def fetch_douban_list(*, main_category: str, sub_category: str, start: int = 0, limit: int = 20) -> dict[str, Any]:
    return _douban_client.get_list_data(main_category, sub_category, start=start, limit=limit)


def _pick_best_by_year(results: list[dict[str, Any]], *, media_type: MediaType, year: str | None) -> dict[str, Any] | None:
    if not results:
        return None
    y = str(year or "").strip()
    if not y:
        return results[0]
    date_key = "release_date" if media_type == "movie" else "first_air_date"
    for item in results:
        d = str(item.get(date_key) or "")
        if d.startswith(y):
            return item
    return results[0]


def _to_tmdb_brief(item: dict[str, Any], *, media_type: MediaType) -> dict[str, Any]:
    if media_type == "movie":
        return {
            "id": item.get("id"),
            "media_type": "movie",
            "title": item.get("title"),
            "original_title": item.get("original_title"),
            "overview": item.get("overview"),
            "poster_path": item.get("poster_path"),
            "vote_average": item.get("vote_average"),
            "release_date": item.get("release_date"),
        }
    return {
        "id": item.get("id"),
        "media_type": "tv",
        "name": item.get("name"),
        "original_name": item.get("original_name"),
        "overview": item.get("overview"),
        "poster_path": item.get("poster_path"),
        "vote_average": item.get("vote_average"),
        "first_air_date": item.get("first_air_date"),
    }


def _match_one(
    client: TMDBClient,
    *,
    media_type: MediaType,
    title: str,
    year: str | None,
) -> dict[str, Any] | None:
    key = (media_type, title, str(year or ""))
    cached = _match_cache.get(key)
    if cached is not None or key in _match_cache:
        return cached

    if media_type == "movie":
        results = client.search_movie_all(title, year=year)
    else:
        results = client.search_tv_all(title, year=year)
    best = _pick_best_by_year(results, media_type=media_type, year=year)
    brief = _to_tmdb_brief(best, media_type=media_type) if best else None
    _match_cache[key] = brief
    return brief


def enrich_douban_items(db: Session, *, main_category: str, items: list[dict[str, Any]]) -> tuple[bool, list[dict[str, Any]]]:
    setting = get_or_create_tmdb_setting(db)
    cfg = get_tmdb_runtime_config(setting)
    api_key = str(cfg.get("api_key") or "").strip()
    if not api_key:
        return False, [{**x, "tmdb": None} for x in items]

    language = str(cfg.get("language") or "zh-CN")
    client = TMDBClient(api_key, language=language)
    media_type = _get_media_type(main_category)

    futures = {}
    for i, item in enumerate(items):
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        year = str(item.get("year") or "").strip() or None
        futures[_get_discovery_executor().submit(_match_one, client, media_type=media_type, title=title, year=year)] = i

    enriched = list(items)
    for f in as_completed(futures):
        idx = futures[f]
        try:
            tmdb = f.result()
        except Exception:
            tmdb = None
        enriched[idx] = {**enriched[idx], "tmdb": tmdb}
    for i, item in enumerate(enriched):
        if "tmdb" not in item:
            enriched[i] = {**item, "tmdb": None}
    return True, enriched


def tmdb_search(
    db: Session, *, q: str, search_type: str = "multi", page: int = 1, year: str | None = None
) -> tuple[bool, list[dict[str, Any]], int, int, int]:
    setting = get_or_create_tmdb_setting(db)
    cfg = get_tmdb_runtime_config(setting)
    api_key = str(cfg.get("api_key") or "").strip()
    if not api_key:
        return False, [], 1, 0, 0
    language = str(cfg.get("language") or "zh-CN")
    st = str(search_type or "multi").strip().lower()

    # 第 1 页优先命中数据库 tmdb_search_cache，避免重复扫描高频打 TMDB API
    if int(page) == 1:
        try:
            cached_results = get_cached_search(db, language=language, media_type=st, query=q, year=year)
            if cached_results is not None:
                return True, cached_results, 1, 1 if cached_results else 0, len(cached_results)
        except Exception as exc:
            logger.debug("tmdb_search_cache read skipped query=%s: %s", q, exc)

    client = TMDBClient(api_key, language=language)

    if st == "movie":
        raw = client.search_movie_page(q, year=year, page=page)
        results = list(raw.get("results") or [])
        out = [_to_tmdb_brief(x, media_type="movie") for x in results]
        if int(page) == 1:
            try:
                put_cached_search(db, language=language, media_type=st, query=q, year=year, results=out)
            except Exception as exc:
                logger.debug("tmdb_search_cache write(movie) skipped query=%s: %s", q, exc)
        return True, out, int(raw.get("page") or page), int(raw.get("total_pages") or 0), int(raw.get("total_results") or 0)
    if st == "tv":
        raw = client.search_tv_page(q, year=year, page=page)
        results = list(raw.get("results") or [])
        out = [_to_tmdb_brief(x, media_type="tv") for x in results]
        if int(page) == 1:
            try:
                put_cached_search(db, language=language, media_type=st, query=q, year=year, results=out)
            except Exception as exc:
                logger.debug("tmdb_search_cache write(tv) skipped query=%s: %s", q, exc)
        return True, out, int(raw.get("page") or page), int(raw.get("total_pages") or 0), int(raw.get("total_results") or 0)

    raw = client.search_multi_page(q, page=page)
    results = list(raw.get("results") or [])
    out: list[dict[str, Any]] = []
    for item in results:
        t = str(item.get("media_type") or "").strip()
        if t not in ("movie", "tv"):
            continue
        out.append(_to_tmdb_brief(item, media_type=t))  # type: ignore[arg-type]
    if int(page) == 1:
        try:
            put_cached_search(db, language=language, media_type=st, query=q, year=year, results=out)
        except Exception as exc:
            logger.debug("tmdb_search_cache write(multi) skipped query=%s: %s", q, exc)
    return True, out, int(raw.get("page") or page), int(raw.get("total_pages") or 0), int(raw.get("total_results") or 0)


def tmdb_discover(
    db: Session,
    *,
    media_type: str = "movie",
    kind: str = "popular",
    page: int = 1,
    year_from: int | None = None,
    year_to: int | None = None,
    original_language: str | None = None,
    genres: list[int] | None = None,
    genre_mode: str = "any",
    min_vote: float | None = None,
) -> tuple[bool, list[dict[str, Any]], int, int, int, dict[str, Any]]:
    """F-064c-1 / F-064c-2: 返回 TMDB 榜单（含筛选器），缓存键包含全部筛选参数防串页。"""
    setting = get_or_create_tmdb_setting(db)
    cfg = get_tmdb_runtime_config(setting)
    api_key = str(cfg.get("api_key") or "").strip()
    if not api_key:
        return False, [], 1, 0, 0, {"ignored": []}
    language = str(cfg.get("language") or "zh-CN")
    mt: MediaType = "tv" if str(media_type or "").strip().lower() == "tv" else "movie"
    k = str(kind or "popular").strip().lower()
    if k not in ("popular", "top_rated", "upcoming"):
        k = "popular"
    p = max(1, min(500, int(page or 1)))
    orig_lang = str(original_language or "").strip().lower() or None
    if orig_lang and orig_lang not in ("zh", "en", "ja", "ko"):
        orig_lang = orig_lang[:8]
    clean_genres = sorted({int(g) for g in (genres or []) if int(g) > 0})
    gm = "all" if str(genre_mode or "any").strip().lower() == "all" else "any"
    mv = round(float(min_vote), 1) if (min_vote is not None and float(min_vote) > 0) else None
    yf = int(year_from) if year_from is not None else None
    yt = int(year_to) if year_to is not None else None

    ignored: list[str] = []
    if k == "upcoming":
        if yf is not None:
            ignored.append("year_from")
        if yt is not None:
            ignored.append("year_to")
        if mv is not None:
            ignored.append("min_vote")
        if clean_genres:
            ignored.append("genres")
        yf, yt, mv, clean_genres = None, None, None, []

    applied_filters = {
        "year_from": yf,
        "year_to": yt,
        "language": orig_lang,
        "genres": clean_genres,
        "genre_mode": gm,
        "min_vote": mv,
        "ignored": ignored,
    }
    cache_key = (language, mt, k, p, yf, yt, orig_lang, tuple(clean_genres), gm, mv)
    cached = _tmdb_discover_cache.get(cache_key)
    if cached is not None:
        items, page_no, total_pages, total_results, cached_filters = cached
        return True, items, page_no, total_pages, total_results, cached_filters

    client = TMDBClient(api_key, language=language)
    raw = client.discover_page(
        mt,
        kind=k,
        page=p,
        year_from=yf,
        year_to=yt,
        original_language=orig_lang,
        genres=clean_genres or None,
        genre_mode=gm,
        min_vote=mv,
    )
    results = list(raw.get("results") or [])
    out = [_to_tmdb_brief(x, media_type=mt) for x in results if isinstance(x, dict)]
    page_no = int(raw.get("page") or p)
    total_pages = int(raw.get("total_pages") or (1 if out else 0))
    total_results = int(raw.get("total_results") or len(out))
    if out:
        _tmdb_discover_cache[cache_key] = (out, page_no, total_pages, total_results, applied_filters)
    return True, out, page_no, total_pages, total_results, applied_filters


def tmdb_detail(
    db: Session,
    *,
    media_type: MediaType,
    tmdb_id: int,
) -> tuple[bool, dict[str, Any] | None, list[int], list[int]]:
    configured, data, update_weekdays, episode_weekdays, _row = get_tmdb_detail_cached(db, media_type=media_type, tmdb_id=tmdb_id)
    return configured, data, update_weekdays, episode_weekdays


def _infer_tv_update_weekdays(tv_id: int, details: dict[str, Any], client: TMDBClient) -> list[int]:
    def parse_day(value: Any) -> int | None:
        try:
            ds = str(value or "").strip()
            if not ds:
                return None
            return date.fromisoformat(ds).isoweekday()
        except ValueError as exc:
            logger.debug("infer tv update weekday parse failed value=%r: %s", value, exc)
            return None

    next_episode = details.get("next_episode_to_air")
    next_day = parse_day(next_episode.get("air_date") if isinstance(next_episode, dict) else None)

    last_ep = details.get("last_episode_to_air")
    season_number = int(last_ep.get("season_number") or 0) if isinstance(last_ep, dict) else 0
    if season_number <= 0:
        seasons = details.get("seasons") if isinstance(details.get("seasons"), list) else []
        best = 0
        for s in seasons:
            if not isinstance(s, dict):
                continue
            n = int(s.get("season_number") or 0)
            if n > best:
                best = n
        season_number = best

    weekdays: list[int] = []
    if season_number > 0:
        season = client.get_tv_season(tv_id, season_number) or {}
        episodes = season.get("episodes") if isinstance(season.get("episodes"), list) else []
        air_dates: list[str] = []
        for ep in episodes:
            if not isinstance(ep, dict):
                continue
            ad = str(ep.get("air_date") or "").strip()
            if ad:
                air_dates.append(ad)
        air_dates.sort()
        for ad in air_dates[-10:]:
            d = parse_day(ad)
            if d is not None:
                weekdays.append(d)

    if next_day is not None:
        weekdays.append(next_day)

    if not weekdays:
        return []

    total = len(weekdays)
    counts = Counter(weekdays)
    most_day, most_count = counts.most_common(1)[0]
    picked: list[int] = []
    if total >= 4 and (most_count / total) >= 0.6:
        picked = [int(most_day)]
    else:
        for d, c in counts.most_common():
            if c >= 2 and (c / total) >= 0.2:
                picked.append(int(d))
        if not picked:
            picked = list({int(x) for x in weekdays})

    picked = sorted({int(x) for x in picked if 1 <= int(x) <= 7})
    return picked[:3]
