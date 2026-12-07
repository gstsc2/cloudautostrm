from __future__ import annotations

from collections import Counter
from datetime import date
import logging
from typing import Any, Literal

from cachetools import TTLCache
from sqlalchemy.orm import Session

from app.services.background_jobs import BackgroundJobExecutorProxy
from app.services.outbound_probe_coordinator import CircuitOpenError, outbound_probe_coordinator
from app.services.tmdb_cache import get_tmdb_detail_cached
from app.services.tmdb_search_cache import get_cached_search, put_cached_search
from app.services.tmdb_settings import get_or_create_tmdb_setting, get_tmdb_runtime_config
from app.thirdparty.douban_client import DoubanClient
from app.thirdparty.tmdb_client import TMDBClient, TmdbUpstreamError

logger = logging.getLogger(__name__)


_douban_client = DoubanClient()
_match_cache: TTLCache[tuple[str, str, str], dict[str, Any] | None] = TTLCache(maxsize=5000, ttl=60 * 60 * 12)
_tmdb_discover_cache: TTLCache[tuple[Any, ...], tuple[list[dict[str, Any]], int, int, int, dict[str, Any]]] = TTLCache(
    maxsize=512, ttl=30 * 60
)
_DISCOVERY_EXECUTOR_PROXY = BackgroundJobExecutorProxy("tmdb_discovery", 6)


def _get_discovery_executor() -> BackgroundJobExecutorProxy:
    return _DISCOVERY_EXECUTOR_PROXY


def shutdown_media_discovery_executor(*, wait: bool = False) -> None:
    """兼容性停机垫片：线程池已统一收口至 OutboundProbeCoordinator 与 BackgroundJobManager。"""
    _DISCOVERY_EXECUTOR_PROXY.shutdown(wait=wait, cancel_futures=True)


def _new_tmdb_client(api_key: str, *, language: str) -> TMDBClient:
    try:
        client = TMDBClient(api_key, language=language, raise_on_error=True)
    except TypeError:
        client = TMDBClient(api_key, language=language)
        client.raise_on_error = True
    return client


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

    def _query() -> dict[str, Any] | None:
        if media_type == "movie":
            results = client.search_movie_all(title, year=year)
        else:
            results = client.search_tv_all(title, year=year)
        best = _pick_best_by_year(results, media_type=media_type, year=year)
        return _to_tmdb_brief(best, media_type=media_type) if best else None

    try:
        brief = outbound_probe_coordinator.execute(
            domain="tmdb",
            source_key="tmdb",
            request_key=f"search:{media_type}:{title}:{year or ''}",
            single_flight=True,
            fn=_query,
        )
    except (CircuitOpenError, TmdbUpstreamError) as exc:
        logger.debug("media_discovery match_one skipped title=%r err=%s", title, exc)
        return None
    _match_cache[key] = brief
    return brief


def _load_tmdb_cfg_short(db: Session | None) -> tuple[str, str]:
    """P1-R1: 复用调用方会话或独立短会话读取 TMDB 配置，绝不对调用方事务执行 rollback()。"""
    if db is not None:
        setting = get_or_create_tmdb_setting(db)
        cfg = get_tmdb_runtime_config(setting)
        return str(cfg.get("api_key") or "").strip(), str(cfg.get("language") or "zh-CN")
    from app.db.session import SessionLocal

    with SessionLocal() as sdb:
        setting = get_or_create_tmdb_setting(sdb)
        cfg = get_tmdb_runtime_config(setting)
        return str(cfg.get("api_key") or "").strip(), str(cfg.get("language") or "zh-CN")


def is_tmdb_configured_short_session() -> bool:
    """P1-R1: 独立短会话读取 TMDB 是否已配置，避免路由在远程 HTTP 期间占持 DB 连接。"""
    api_key, _lang = _load_tmdb_cfg_short(None)
    return bool(api_key)


def _read_cached_search_short(
    db: Session | None, *, language: str, media_type: str, query: str, year: str | None
) -> list[dict[str, Any]] | None:
    if db is not None:
        return get_cached_search(db, language=language, media_type=media_type, query=query, year=year)
    from app.db.session import SessionLocal

    with SessionLocal() as sdb:
        return get_cached_search(sdb, language=language, media_type=media_type, query=query, year=year)


def _write_cached_search_short(
    db: Session | None,
    *,
    language: str,
    media_type: str,
    query: str,
    year: str | None,
    results: list[dict[str, Any]],
) -> None:
    if db is not None:
        put_cached_search(db, language=language, media_type=media_type, query=query, year=year, results=results)
        return
    from app.db.session import SessionLocal

    with SessionLocal() as wdb:
        put_cached_search(wdb, language=language, media_type=media_type, query=query, year=year, results=results)
        wdb.commit()


def enrich_douban_items(db: Session | None, *, main_category: str, items: list[dict[str, Any]]) -> tuple[bool, list[dict[str, Any]]]:
    api_key, language = _load_tmdb_cfg_short(db)
    if not api_key:
        return False, [{**x, "tmdb": None} for x in items]

    client = _new_tmdb_client(api_key, language=language)
    media_type = _get_media_type(main_category)

    indexed_tasks: list[tuple[int, tuple[str, Any]]] = []
    for i, item in enumerate(items):
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        year = str(item.get("year") or "").strip() or None
        indexed_tasks.append(
            (
                i,
                (
                    "tmdb",
                    lambda t=title, y=year: _match_one(client, media_type=media_type, title=t, year=y),
                ),
            )
        )

    enriched = list(items)
    if indexed_tasks:
        outcomes = outbound_probe_coordinator.map_bounded(
            domain="tmdb",
            tasks=[task for _idx, task in indexed_tasks],
            wrap_execute=False,
        )
        for (_pos, val, exc), (item_idx, _task) in zip(outcomes, indexed_tasks):
            tmdb = None if exc is not None else val
            enriched[item_idx] = {**enriched[item_idx], "tmdb": tmdb}
    for i, item in enumerate(enriched):
        if "tmdb" not in item:
            enriched[i] = {**item, "tmdb": None}
    return True, enriched


def tmdb_search(
    db: Session | None, *, q: str, search_type: str = "multi", page: int = 1, year: str | None = None
) -> tuple[bool, list[dict[str, Any]], int, int, int]:
    api_key, language = _load_tmdb_cfg_short(db)
    if not api_key:
        return False, [], 1, 0, 0
    st = str(search_type or "multi").strip().lower()

    # 第 1 页优先命中数据库 tmdb_search_cache，避免重复扫描高频打 TMDB API
    if int(page) == 1:
        try:
            cached_results = _read_cached_search_short(db, language=language, media_type=st, query=q, year=year)
            if cached_results is not None:
                return True, cached_results, 1, 1 if cached_results else 0, len(cached_results)
        except Exception as exc:
            logger.debug("tmdb_search_cache read skipped query=%s: %s", q, exc)

    client = _new_tmdb_client(api_key, language=language)
    req_key = f"page_search:{st}:{language}:{q}:{year or ''}:{int(page)}"

    if st == "movie":
        try:
            raw = outbound_probe_coordinator.execute(
                domain="tmdb",
                source_key="tmdb",
                request_key=req_key,
                single_flight=True,
                fn=lambda: client.search_movie_page(q, year=year, page=page),
            )
        except (CircuitOpenError, TmdbUpstreamError) as exc:
            logger.warning("tmdb_search(movie) upstream skipped query=%r err=%s", q, exc)
            return True, [], int(page), 0, 0
        results = list(raw.get("results") or [])
        out = [_to_tmdb_brief(x, media_type="movie") for x in results]
        if int(page) == 1:
            try:
                _write_cached_search_short(db, language=language, media_type=st, query=q, year=year, results=out)
            except Exception as exc:
                logger.debug("tmdb_search_cache write(movie) skipped query=%s: %s", q, exc)
        return True, out, int(raw.get("page") or page), int(raw.get("total_pages") or 0), int(raw.get("total_results") or 0)
    if st == "tv":
        try:
            raw = outbound_probe_coordinator.execute(
                domain="tmdb",
                source_key="tmdb",
                request_key=req_key,
                single_flight=True,
                fn=lambda: client.search_tv_page(q, year=year, page=page),
            )
        except (CircuitOpenError, TmdbUpstreamError) as exc:
            logger.warning("tmdb_search(tv) upstream skipped query=%r err=%s", q, exc)
            return True, [], int(page), 0, 0
        results = list(raw.get("results") or [])
        out = [_to_tmdb_brief(x, media_type="tv") for x in results]
        if int(page) == 1:
            try:
                _write_cached_search_short(db, language=language, media_type=st, query=q, year=year, results=out)
            except Exception as exc:
                logger.debug("tmdb_search_cache write(tv) skipped query=%s: %s", q, exc)
        return True, out, int(raw.get("page") or page), int(raw.get("total_pages") or 0), int(raw.get("total_results") or 0)

    try:
        raw = outbound_probe_coordinator.execute(
            domain="tmdb",
            source_key="tmdb",
            request_key=req_key,
            single_flight=True,
            fn=lambda: client.search_multi_page(q, page=page),
        )
    except (CircuitOpenError, TmdbUpstreamError) as exc:
        logger.warning("tmdb_search(multi) upstream skipped query=%r err=%s", q, exc)
        return True, [], int(page), 0, 0
    results = list(raw.get("results") or [])
    out: list[dict[str, Any]] = []
    for item in results:
        t = str(item.get("media_type") or "").strip()
        if t not in ("movie", "tv"):
            continue
        out.append(_to_tmdb_brief(item, media_type=t))  # type: ignore[arg-type]
    if int(page) == 1:
        try:
            _write_cached_search_short(db, language=language, media_type=st, query=q, year=year, results=out)
        except Exception as exc:
            logger.debug("tmdb_search_cache write(multi) skipped query=%s: %s", q, exc)
    return True, out, int(raw.get("page") or page), int(raw.get("total_pages") or 0), int(raw.get("total_results") or 0)


def tmdb_discover(
    db: Session | None,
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
    api_key, language = _load_tmdb_cfg_short(db)
    if not api_key:
        return False, [], 1, 0, 0, {"ignored": []}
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

    client = _new_tmdb_client(api_key, language=language)
    req_key = f"discover:{language}:{mt}:{k}:{p}:{yf}:{yt}:{orig_lang}:{','.join(map(str, clean_genres))}:{gm}:{mv}"
    try:
        raw = outbound_probe_coordinator.execute(
            domain="tmdb",
            source_key="tmdb",
            request_key=req_key,
            single_flight=True,
            fn=lambda: client.discover_page(
                mt,
                kind=k,
                page=p,
                year_from=yf,
                year_to=yt,
                original_language=orig_lang,
                genres=clean_genres or None,
                genre_mode=gm,
                min_vote=mv,
            ),
        )
    except (CircuitOpenError, TmdbUpstreamError) as exc:
        logger.warning("tmdb_discover upstream skipped media_type=%s err=%s", mt, exc)
        return True, [], p, 0, 0, applied_filters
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
