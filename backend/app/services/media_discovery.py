from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import logging
from typing import Any, Literal

from cachetools import TTLCache
from sqlalchemy.orm import Session

from app.core.net_safety import scrub_sensitive_text
from app.db.session import worker_read_session
from app.models.tmdb_setting import TMDBSetting
from app.services.background_jobs import BackgroundJobExecutorProxy
from app.services.outbound_probe_coordinator import (
    CircuitOpenError,
    NeutralProbeError,
    OutboundBusyError,
    outbound_probe_coordinator,
)
from app.services.tmdb_cache import get_tmdb_detail_cached, infer_tv_update_weekdays
from app.services.tmdb_search_cache import get_cached_search, put_cached_search
from app.services.tmdb_settings import DEFAULT_TMDB_SETTING_ID, get_or_create_tmdb_setting, get_tmdb_runtime_config
from app.thirdparty.douban_client import DoubanClient
from app.thirdparty.tmdb_client import TMDBClient, TmdbUpstreamError

logger = logging.getLogger(__name__)

_TMDB_SEARCH_STRICT_ERRORS: ContextVar[bool] = ContextVar("tmdb_search_strict_errors", default=False)


@contextmanager
def tmdb_search_strict_errors():
    """在自动识别等需区分“0 命中”与“上游故障”的上下文中启用严格异常传播（不改变 tmdb_search 调用签名）。"""
    token = _TMDB_SEARCH_STRICT_ERRORS.set(True)
    try:
        yield
    finally:
        _TMDB_SEARCH_STRICT_ERRORS.reset(token)


_douban_client = DoubanClient()
_match_cache: TTLCache[tuple[str, str, str], dict[str, Any]] = TTLCache(maxsize=5000, ttl=60 * 60 * 12)
# v3.5.0 止血：未命中负缓存独立缩短至 5 分钟（300s），避免新片刚上架被锁死 12 小时
_match_negative_cache: TTLCache[tuple[str, str, str], bool] = TTLCache(maxsize=5000, ttl=5 * 60)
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


class _DoubanRankingFailure(RuntimeError):
    def __init__(
        self,
        payload: dict[str, Any],
        *,
        status_code: int | None = None,
        raw_count: int = 0,
    ) -> None:
        super().__init__(str(payload.get("message") or "豆瓣榜单拉取失败"))
        self.payload = payload
        self.status_code = status_code
        self.raw_count = raw_count


def fetch_douban_list(
    *,
    main_category: str,
    sub_category: str,
    start: int = 0,
    limit: int = 20,
    force_half_open: bool = False,
) -> dict[str, Any]:
    from app.core.subscription_http import propagate_trace, trace_fetch
    from app.services.outbound_probe_coordinator import CircuitOpenError, outbound_probe_coordinator

    def _call() -> tuple[dict[str, Any], int | None, int]:
        with trace_fetch() as inner_trace:
            try:
                res = _douban_client.get_list_data(main_category, sub_category, start=start, limit=limit)
            except Exception as exc:
                if inner_trace.status is not None and not hasattr(exc, "status_code"):
                    try:
                        setattr(exc, "status_code", inner_trace.status)
                    except (AttributeError, TypeError) as set_exc:
                        logger.debug("douban ranking attach status_code skipped: %s", type(set_exc).__name__)
                setattr(exc, "_trace_status", inner_trace.status)
                setattr(exc, "_trace_raw_count", inner_trace.raw_count)
                raise
            if isinstance(res, dict) and res.get("success") is False:
                sc = res.get("status_code") or inner_trace.status
                raise _DoubanRankingFailure(
                    res,
                    status_code=int(sc) if isinstance(sc, int) else None,
                    raw_count=inner_trace.raw_count,
                )
            return res, inner_trace.status, inner_trace.raw_count

    try:
        res, traced_status, traced_raw = outbound_probe_coordinator.execute(
            domain="douban",
            source_key="douban_ranking",
            request_key=f"douban:{main_category}:{sub_category}:{start}:{limit}",
            single_flight=True,
            force_half_open=force_half_open,
            fn=_call,
        )
        propagate_trace(traced_status, traced_raw)
        return res
    except CircuitOpenError as ce:
        rem = max(1, int(round(ce.remaining_seconds)))
        return {
            "success": False,
            "message": f"豆瓣榜单请求连续失败已熔断冷却（约 {rem} 秒后重试）",
            "data": {"items": [], "total": 0},
        }
    except _DoubanRankingFailure as df:
        propagate_trace(df.status_code, df.raw_count)
        return df.payload
    except Exception as exc:
        propagate_trace(
            getattr(exc, "_trace_status", None) or getattr(exc, "status_code", None),
            int(getattr(exc, "_trace_raw_count", 0) or 0),
        )
        raise


def _pick_best_by_year(results: list[dict[str, Any]], *, media_type: MediaType, year: str | None) -> dict[str, Any] | None:
    """按年份择优；显式提供年份时若全部候选年份偏差 >1 年则宁可返回 None 绝不误塞同名老片。"""
    if not results:
        return None
    y = str(year or "").strip()
    if not y:
        return results[0]
    date_key = "release_date" if media_type == "movie" else "first_air_date"
    for item in results:
        d = str(item.get(date_key) or "").strip()
        if d.startswith(y):
            return item
    if y.isdigit() and len(y) == 4:
        target_y = int(y)
        for item in results:
            d = str(item.get(date_key) or "").strip()[:4]
            if d.isdigit() and abs(int(d) - target_y) <= 1:
                return item
        # 显式年份存在时，绝不返回已证实年份偏差 >1 年的候选（即使列表中混有缺日期条目）
        first_year = str(results[0].get(date_key) or "").strip()[:4]
        if first_year.isdigit() and abs(int(first_year) - target_y) > 1:
            return None
        for item in results:
            d = str(item.get(date_key) or "").strip()[:4]
            if not d.isdigit():
                return item
        return None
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
    if cached is not None:
        return cached
    if key in _match_negative_cache:
        return None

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
    if brief is None:
        _match_negative_cache[key] = True
    else:
        _match_negative_cache.pop(key, None)
        _match_cache[key] = brief
    return brief


def _load_tmdb_cfg_short(db: Session | None) -> tuple[str, str]:
    """P1-R1: 复用调用方会话或独立短会话读取 TMDB 配置，绝不对调用方事务执行 rollback()。"""
    if db is not None:
        with worker_read_session(db) as reader:
            setting = (get_or_create_tmdb_setting(db) if reader is db
                       else reader.get(TMDBSetting, DEFAULT_TMDB_SETTING_ID))
            cfg = get_tmdb_runtime_config(setting) if setting is not None else {}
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
    db: Session | None,
    *,
    q: str,
    search_type: str = "multi",
    page: int = 1,
    year: str | None = None,
    raise_on_upstream_error: bool = False,
) -> tuple[bool, list[dict[str, Any]], int, int, int]:
    api_key, language = _load_tmdb_cfg_short(db)
    if not api_key:
        return False, [], 1, 0, 0
    st = str(search_type or "multi").strip().lower()
    strict_err = bool(raise_on_upstream_error or _TMDB_SEARCH_STRICT_ERRORS.get())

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
    _upstream_errors = (CircuitOpenError, TmdbUpstreamError, OutboundBusyError, NeutralProbeError, ValueError)

    if st == "movie":
        try:
            raw = outbound_probe_coordinator.execute(
                domain="tmdb",
                source_key="tmdb",
                request_key=req_key,
                single_flight=True,
                fn=lambda: client.search_movie_page(q, year=year, page=page),
            )
            if not isinstance(raw, dict) or not isinstance(raw.get("results"), list):
                raise ValueError("TMDB 搜索返回缺少有效 results 列表")
        except _upstream_errors as exc:
            logger.warning("tmdb_search(movie) upstream skipped query=%r err=%s", q, scrub_sensitive_text(str(exc)))
            if strict_err:
                raise
            return True, [], int(page), 0, 0
        results = list(raw["results"])
        out = [_to_tmdb_brief(x, media_type="movie") for x in results if isinstance(x, dict)]
        if int(page) == 1 and out:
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
            if not isinstance(raw, dict) or not isinstance(raw.get("results"), list):
                raise ValueError("TMDB 搜索返回缺少有效 results 列表")
        except _upstream_errors as exc:
            logger.warning("tmdb_search(tv) upstream skipped query=%r err=%s", q, scrub_sensitive_text(str(exc)))
            if strict_err:
                raise
            return True, [], int(page), 0, 0
        results = list(raw["results"])
        out = [_to_tmdb_brief(x, media_type="tv") for x in results if isinstance(x, dict)]
        if int(page) == 1 and out:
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
        if not isinstance(raw, dict) or not isinstance(raw.get("results"), list):
            raise ValueError("TMDB 搜索返回缺少有效 results 列表")
    except _upstream_errors as exc:
        logger.warning("tmdb_search(multi) upstream skipped query=%r err=%s", q, scrub_sensitive_text(str(exc)))
        if strict_err:
            raise
        return True, [], int(page), 0, 0
    results = list(raw["results"])
    out: list[dict[str, Any]] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        t = str(item.get("media_type") or "").strip()
        if t not in ("movie", "tv"):
            continue
        out.append(_to_tmdb_brief(item, media_type=t))  # type: ignore[arg-type]
    if int(page) == 1 and out:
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
    except (CircuitOpenError, TmdbUpstreamError, OutboundBusyError, NeutralProbeError, ValueError) as exc:
        logger.warning("tmdb_discover upstream skipped media_type=%s err=%s", mt, scrub_sensitive_text(str(exc)))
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
    db: Session | None,
    *,
    media_type: MediaType,
    tmdb_id: int,
) -> tuple[bool, dict[str, Any] | None, list[int], list[int]]:
    """支持短会话路径（db=None 时仅在读写缓存时短开 Session，绝不持 DB 连接跨越 TMDB HTTP 请求）。"""
    if db is not None:
        configured, data, update_weekdays, episode_weekdays, _row = get_tmdb_detail_cached(
            db, media_type=media_type, tmdb_id=tmdb_id
        )
        return configured, data, update_weekdays, episode_weekdays
    from app.db.session import SessionLocal

    with SessionLocal() as sdb:
        configured, data, update_weekdays, episode_weekdays, _row = get_tmdb_detail_cached(
            sdb, media_type=media_type, tmdb_id=tmdb_id
        )
        sdb.commit()
        return configured, data, update_weekdays, episode_weekdays


def _infer_tv_update_weekdays(tv_id: int, details: dict[str, Any], client: TMDBClient) -> list[int]:
    return infer_tv_update_weekdays(tv_id, details, client)
