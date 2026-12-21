from __future__ import annotations

import logging
import posixpath
from urllib.parse import urlparse, urlunparse

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.orm import Session
import requests

from app.core.deps import require_permissions, require_permissions_scoped
from app.core.errors import bad_request
from app.core.permissions import TASK_READ
from app.core.settings import settings
from app.db.session import get_db
from app.schemas.media_discovery import DoubanCategoryListOut, MediaDiscoverListOut, TMDBDetailOut, TMDBSearchListOut
from app.services.media_discovery import (
    fetch_douban_list,
    is_tmdb_configured_short_session,
    list_douban_categories,
    tmdb_detail,
    tmdb_discover,
    tmdb_search,
)
from app.services.proxy_image_cache import ProxyImageCacheConfig, fetch_store_and_build_response, resolve_proxy_image_cache_dir, try_build_cached_response
from app.services.tmdb_settings import get_or_create_tmdb_setting, get_tmdb_runtime_config
from app.thirdparty.douban_client import DoubanClient


router = APIRouter()
logger = logging.getLogger(__name__)
_douban = DoubanClient()
_TMDB_DISCOVER_MAX_PAGE = 500


@router.get("/douban/categories", response_model=DoubanCategoryListOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_douban_categories() -> DoubanCategoryListOut:
    return DoubanCategoryListOut(categories=list_douban_categories())


@router.get("/douban/list", response_model=MediaDiscoverListOut, dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def get_douban_list(
    main_category: str = Query(..., min_length=1, max_length=64),
    sub_category: str = Query("", max_length=64),
    start: int = Query(0, ge=0, le=5000),
    limit: int = Query(20, ge=1, le=50),
) -> MediaDiscoverListOut:
    raw = fetch_douban_list(main_category=main_category, sub_category=sub_category, start=start, limit=limit)
    data = raw.get("data") or {}
    items = list(data.get("items") or [])
    total = int(data.get("total") or len(items))

    tmdb_configured = is_tmdb_configured_short_session()

    enriched = [{**x, "tmdb": None} for x in items]
    return MediaDiscoverListOut(
        success=bool(raw.get("success", True)),
        message=raw.get("message"),
        notice=raw.get("notice"),
        tmdb_configured=tmdb_configured,
        is_mock_data=data.get("is_mock_data"),
        mock_reason=data.get("mock_reason"),
        total=total,
        items=enriched,
    )


@router.get("/search", response_model=TMDBSearchListOut, dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def get_tmdb_search(
    q: str = Query(..., min_length=1, max_length=128),
    type: str = Query("multi", max_length=16),
    page: int = Query(1, ge=1, le=500),
    year: str | None = Query(default=None, max_length=8),
) -> TMDBSearchListOut:
    configured, items, page_no, total_pages, total_results = tmdb_search(None, q=q, search_type=type, page=page, year=year)
    return TMDBSearchListOut(
        configured=configured,
        page=page_no,
        total_pages=total_pages,
        total_results=total_results,
        items=items,
    )


@router.get("/tmdb/discover", response_model=TMDBSearchListOut, dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def get_tmdb_discover(
    type: str = Query("movie", max_length=16),
    kind: str = Query("popular", max_length=32),
    page: int = Query(1, ge=1, le=_TMDB_DISCOVER_MAX_PAGE),
    year_from: int | None = Query(default=None, ge=1900, le=2100),
    year_to: int | None = Query(default=None, ge=1900, le=2100),
    language: str | None = Query(default=None, max_length=16),
    genres: str | None = Query(default=None, max_length=128),
    genre_mode: str = Query("any", max_length=8),
    min_vote: float | None = Query(default=None, ge=0.0, le=10.0),
) -> TMDBSearchListOut:
    """F-064c-1 / F-064c-2: 影视发现页 TMDB 榜单（含年份/语言/类型片/最低评分筛选）。"""
    parsed_genres: list[int] = []
    if genres:
        for chunk in str(genres).replace("|", ",").split(","):
            s = chunk.strip()
            if s.isdigit():
                parsed_genres.append(int(s))
    extra_kwargs: dict[str, object] = {}
    if year_from is not None:
        extra_kwargs["year_from"] = year_from
    if year_to is not None:
        extra_kwargs["year_to"] = year_to
    if language:
        extra_kwargs["original_language"] = language
    if parsed_genres:
        extra_kwargs["genres"] = parsed_genres
    if genre_mode and genre_mode != "any":
        extra_kwargs["genre_mode"] = genre_mode
    if min_vote is not None:
        extra_kwargs["min_vote"] = min_vote

    res = tmdb_discover(
        None,
        media_type=type,
        kind=kind,
        page=page,
        **extra_kwargs,
    )
    if len(res) == 6:
        configured, items, page_no, total_pages, total_results, applied_filters = res
    else:
        configured, items, page_no, total_pages, total_results = res
        applied_filters = None
    return TMDBSearchListOut(
        configured=configured,
        page=page_no,
        total_pages=min(int(total_pages or 0), _TMDB_DISCOVER_MAX_PAGE),
        total_results=total_results,
        items=items,
        applied_filters=applied_filters,
    )


@router.get("/{media_type}/{tmdb_id}", response_model=TMDBDetailOut, dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def get_tmdb_detail(
    media_type: str,
    tmdb_id: int,
) -> TMDBDetailOut:
    mt = str(media_type or "").strip().lower()
    if mt not in ("movie", "tv"):
        raise bad_request("INVALID_MEDIA_TYPE", "media_type 仅支持 movie 或 tv")
    _configured, data, update_weekdays, episode_weekdays = tmdb_detail(None, media_type=mt, tmdb_id=tmdb_id)  # type: ignore[arg-type]
    return TMDBDetailOut(
        media_type=mt,
        data=data or {},
        update_weekdays=update_weekdays or [],
        episode_weekdays=episode_weekdays or [],
    )


_ALLOWED_PROXY_IMAGE_EXTS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"})


def _normalize_and_validate_proxy_image_url(raw_url: str) -> str | None:
    from app.core.net_safety import validate_outbound_url

    text = str(raw_url or "").strip()
    if not text or any(ch in text for ch in ("\r", "\n", "\x00")):
        return None
    try:
        parsed = urlparse(text)
    except ValueError as exc:
        logger.debug("proxy-image invalid url format: %s", exc)
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    try:
        port = parsed.port
    except ValueError as exc:
        logger.debug("proxy-image invalid port: %s", exc)
        return None
    if port not in (None, 80, 443):
        return None
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    is_douban = host in ("doubanio.com", "douban.com") or host.endswith(".doubanio.com") or host.endswith(".douban.com")
    if not is_douban:
        return None
    path_str = parsed.path or ""
    if not path_str or ".." in path_str.split("/"):
        return None
    ext = posixpath.splitext(path_str.lower())[1]
    if ext not in _ALLOWED_PROXY_IMAGE_EXTS:
        return None
    norm_netloc = host if (port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443)) else f"{host}:{port}"
    clean_url = urlunparse((scheme, norm_netloc, path_str, "", "", ""))
    try:
        validate_outbound_url(clean_url, allow_private_networks=False, allow_loopback=False, resolve_dns=True)
    except ValueError as exc:
        logger.debug("proxy-image outbound url rejected: %s", exc)
        return None
    return clean_url


@router.get("/proxy-image")
def get_proxy_image(request: Request, url: str = Query(..., min_length=8, max_length=2048)):
    clean_url = _normalize_and_validate_proxy_image_url(url)
    if not clean_url:
        return Response(status_code=400)

    ua = str(_douban.session.headers.get("User-Agent") or "").strip()
    if not ua:
        ua = "Mozilla/5.0 (iPhone; CPU iPhone OS 14_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/14.0 Mobile/15E148 Safari/604.1"
    headers = {
        "User-Agent": ua,
        "Referer": "https://movie.douban.com/",
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }

    try:
        ttl = max(int(settings.media_proxy_image_cache_ttl_seconds or 0), 1)
        cache_control = f"public, max-age={ttl}"
        cfg = ProxyImageCacheConfig(
            enabled=bool(settings.media_proxy_image_cache_enabled),
            cache_dir=resolve_proxy_image_cache_dir(
                app_data_dir=settings.resolved_app_data_dir,
                database_url=settings.database_url,
                explicit_dir=settings.media_proxy_image_cache_dir,
            ),
            ttl_seconds=ttl,
            max_file_bytes=int(settings.media_proxy_image_cache_max_file_bytes or 0),
            max_total_bytes=int(settings.media_proxy_image_cache_max_total_bytes or 0),
        )

        cached, _state = try_build_cached_response(
            cfg=cfg,
            url=clean_url,
            if_none_match=request.headers.get("if-none-match"),
            cache_control=cache_control,
        )
        if cached is not None:
            return cached

        res, _state = fetch_store_and_build_response(cfg=cfg, session=_douban.session, url=clean_url, cache_control=cache_control, headers=headers)
        return res
    except requests.RequestException as exc:
        status = 404
        if getattr(exc, "response", None) is not None and getattr(exc.response, "status_code", None) is not None:
            status = int(exc.response.status_code)
        return Response(status_code=status)
