from __future__ import annotations

import logging
import time
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from typing import Any, Optional

import requests

from app.core.net_safety import mask_secrets
from app.core.subscription_http import checked_list, count_raw, safe_fetch
from app.core.outbound import apply_outbound_proxies


logger = logging.getLogger(__name__)


class TmdbUpstreamError(RuntimeError):
    """TMDB 上游可恢复异常（HTTP 429 / 5xx / 超时 / 连接异常），携带 status_code 与 retry_after_seconds。"""

    def __init__(
        self,
        *,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
        message: str = "TMDB upstream error",
    ) -> None:
        clean_msg = mask_secrets(str(message or "TMDB upstream error"))
        super().__init__(clean_msg)
        self.status_code = int(status_code) if status_code is not None else None
        self.retry_after_seconds = float(retry_after_seconds) if retry_after_seconds is not None else None
        self.message = clean_msg


class TmdbPartialRateLimit(TmdbUpstreamError):
    """让协调器先记录冷却，再由缓存层取回已成功的部分。"""

    def __init__(self, partial_detail, retry_after):
        super().__init__(status_code=429, retry_after_seconds=retry_after, message="TMDB HTTP 429")
        self.partial_detail = partial_detail
        self.retry_after = retry_after


def _parse_retry_after_header(resp: Any) -> float | None:
    hdrs = getattr(resp, "headers", None)
    if not hdrs:
        return None
    raw = None
    for k in ("Retry-After", "retry-after"):
        if k in hdrs:
            raw = hdrs.get(k)
            break
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        val = float(text)
        return max(1.0, val)
    except (TypeError, ValueError) as exc:
        logger.debug("parse TMDB Retry-After header failed value=%r: %s", raw, exc)
        return None


def _extract_upstream_status_and_retry(exc: BaseException) -> tuple[int | None, float | None]:
    if isinstance(exc, TmdbUpstreamError):
        return exc.status_code, exc.retry_after_seconds
    resp = getattr(exc, "response", None)
    if resp is not None:
        try:
            code = int(getattr(resp, "status_code", 0) or 0) or None
        except (TypeError, ValueError):
            code = None
        ra = _parse_retry_after_header(resp)
        if code == 429 and ra is None:
            ra = 60.0
        return code, ra
    status = getattr(exc, "status_code", None)
    if status == 429:
        return 429, getattr(exc, "retry_after_seconds", None) or 60.0
    msg = str(exc)
    for code in (500, 502, 503, 504):
        if f" {code} " in msg or f"HTTP {code}" in msg or f"too many {code}" in msg.lower():
            return code, None
    return None, None


_deadline = ContextVar("tmdb_deadline", default=None)
_cancel = ContextVar("tmdb_cancel", default=None)


def check_tmdb_active(deadline):
    event = _cancel.get()
    if (event is not None and event.is_set()) or time.monotonic() >= deadline:
        raise TmdbUpstreamError(message="TMDB 请求已取消或时间预算已耗尽")


@contextmanager
def tmdb_request_budget(seconds: float, *, deadline=None, cancel_event=None):
    deadline = min(time.monotonic() + seconds, deadline if deadline is not None else float("inf"))
    if _deadline.get() is not None:
        deadline = min(deadline, _deadline.get())
    token = _deadline.set(deadline)
    cancel_token = _cancel.set(cancel_event or _cancel.get())
    try:
        check_tmdb_active(deadline)
        yield deadline
    finally:
        _cancel.reset(cancel_token)
        _deadline.reset(token)


class TMDBClient:
    def __init__(self, api_key: str | None = None, *, language: str = "zh-CN", raise_on_error: bool = False):
        self.api_key = api_key
        self.primary_url = "https://api.tmdb.org/3"
        self.backup_url = "https://api.themoviedb.org/3"
        self.language = language
        self.raise_on_error = bool(raise_on_error)

        self._local = threading.local()
        self._cache_lock = threading.Lock()
        self._cache: dict[Any, Any] = {}
        self._cache_ttl_seconds = 600

    @property
    def session(self):
        # requests 默认不重试。仅在请求层切换一次域名，避免重试与 Retry-After 叠加。
        if not hasattr(self._local, "session"):
            session = requests.Session()
            try:
                apply_outbound_proxies(session, "tmdb")
            except Exception as exc:
                logger.debug("TMDB apply_outbound_proxies skipped: %s", mask_secrets(exc))
            self._local.session = session
        return self._local.session

    def is_configured(self) -> bool:
        return bool(self.api_key and str(self.api_key).strip())

    def probe_connectivity(self, *, timeout: float | None = None) -> tuple[bool, int, str]:
        """R2-77 / R2-79: 真实连通性探测（启用出站代理时自动放宽预算至 10s，避免误报红；异常脱敏绝不泄露 api_key）。"""
        if not self.is_configured():
            return False, 0, "未配置 TMDB API Key"
        t0 = time.monotonic()
        proxies = dict(self.session.proxies or {}) or None
        last_err = ""
        if timeout is None:
            budget = 10.0 if proxies else 4.0
        else:
            budget = max(0.5, float(timeout))
        urls = [self.primary_url, self.backup_url]
        for idx, base in enumerate(urls):
            remaining = budget - (time.monotonic() - t0)
            if remaining <= 0.2:
                break
            req_timeout = min(remaining, max(2.0, budget * 0.65)) if idx == 0 else remaining
            try:
                resp = safe_fetch(
                    f"{base}/configuration",
                    params={"api_key": self.api_key},
                    proxies=proxies,
                    timeout=req_timeout,
                )
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                if resp.status_code == 200:
                    return True, elapsed_ms, "连接正常"
                if resp.status_code in (401, 403):
                    return False, elapsed_ms, f"API Key 鉴权失败（HTTP {resp.status_code}）"
                last_err = f"HTTP {resp.status_code}"
                if resp.status_code == 429:
                    break
            except Exception as exc:
                last_err = mask_secrets(str(exc))
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return False, elapsed_ms, mask_secrets(last_err or "连接超时")

    def _make_request(
        self,
        endpoint: str,
        params: dict[str, Any] | None = None,
        *,
        raise_on_error: bool | None = None,
    ) -> Optional[dict[str, Any]]:
        if not self.is_configured():
            return None

        eff_raise = self.raise_on_error if raise_on_error is None else bool(raise_on_error)
        req_params: dict[str, Any] = dict(params) if params is not None else {}
        req_params.setdefault("language", self.language)
        req_params.update({"api_key": self.api_key, "include_adult": False})

        try:
            from time import time as _now

            cache_key = (endpoint, tuple(sorted(req_params.items())))
            with self._cache_lock:
                cached = self._cache.get(cache_key)
            if cached and (_now() - cached[0]) < self._cache_ttl_seconds:
                return deepcopy(cached[1])
        except Exception:
            cache_key = None

        def _do_get(base_url: str) -> Optional[dict[str, Any]]:
            url = f"{base_url}{endpoint}"
            session = self.session
            check_tmdb_active(deadline)
            remaining = deadline - time.monotonic()
            if remaining < 1:
                raise TmdbUpstreamError(message="TMDB 请求时间预算已耗尽")
            response = safe_fetch(url, session=session, params=req_params, timeout=min(4.0, remaining),
                                  check_active=lambda: check_tmdb_active(deadline))
            check_tmdb_active(deadline)
            status_code = getattr(response, "status_code", 200)
            is_search_endpoint = str(endpoint or "").startswith("/search/")
            if status_code == 304:
                if is_search_endpoint and eff_raise:
                    raise TmdbUpstreamError(
                        status_code=304,
                        message=f"TMDB 搜索端点返回异常 HTTP 304 ({endpoint})",
                    )
                return {"items": [], "results": [], "cast": [], "crew": []}
            if status_code == 404:
                if is_search_endpoint and eff_raise:
                    raise TmdbUpstreamError(
                        status_code=404,
                        message=f"TMDB 搜索端点异常返回 HTTP 404 ({endpoint})",
                    )
                return None
            if status_code in (401, 403) and eff_raise:
                raise TmdbUpstreamError(
                    status_code=int(status_code),
                    message=f"TMDB API Key 鉴权失败（HTTP {status_code}，{endpoint}）",
                )
            if status_code == 429:
                ra = _parse_retry_after_header(response)
                raise TmdbUpstreamError(
                    status_code=429,
                    retry_after_seconds=ra if ra is not None else 60.0,
                    message=f"TMDB HTTP 429 Too Many Requests ({endpoint})",
                )
            response.raise_for_status()
            data = response.json()
            check_tmdb_active(deadline)
            if eff_raise and not isinstance(data, dict):
                raise ValueError("TMDB 未返回有效对象")
            try:
                if cache_key is not None:
                    with self._cache_lock:
                        if len(self._cache) >= 256:
                            self._cache.pop(next(iter(self._cache)))
                        self._cache[cache_key] = (_now(), deepcopy(data))
            except TypeError as exc:
                logger.debug("TMDB cache store skipped: %s", exc)
            return data

        deadline = _deadline.get() or (time.monotonic() + 8.0)
        for base in (self.primary_url, self.backup_url):
            try:
                return _do_get(base)
            except TmdbUpstreamError:
                if eff_raise:
                    raise
                return None
            except Exception as exc:
                sc, ra = _extract_upstream_status_and_retry(exc)
                if base == self.primary_url and sc not in (401, 403, 429):
                    logger.debug("TMDB主地址请求失败: %s", mask_secrets(exc))
                    continue
                if eff_raise:
                    raise TmdbUpstreamError(
                        status_code=sc, retry_after_seconds=ra,
                        message=f"TMDB 请求失败: {mask_secrets(exc)}",
                    ) from exc
                logger.error("TMDB请求失败: %s", mask_secrets(exc))
        return None

    def search_tv_all(
        self,
        query: str,
        year: str | None = None,
        *,
        raise_on_error: bool | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"query": query}
        if year:
            params["first_air_date_year"] = year
        result = self._make_request("/search/tv", params, raise_on_error=raise_on_error)
        if result and result.get("results"):
            return list(result["results"])
        return []

    def search_movie_all(
        self,
        query: str,
        year: str | None = None,
        *,
        raise_on_error: bool | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"query": query}
        if year:
            params["year"] = year
        result = self._make_request("/search/movie", params, raise_on_error=raise_on_error)
        if result and result.get("results"):
            return list(result["results"])
        return []

    def search_multi(self, query: str, *, raise_on_error: bool | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"query": query}
        result = self._make_request("/search/multi", params, raise_on_error=raise_on_error)
        if result and result.get("results"):
            return list(result["results"])
        return []

    def search_tv_page(
        self,
        query: str,
        *,
        year: str | None = None,
        page: int = 1,
        raise_on_error: bool | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"query": query, "page": page}
        if year:
            params["first_air_date_year"] = year
        strict = self.raise_on_error if raise_on_error is None else bool(raise_on_error)
        result = self._make_request("/search/tv", params, raise_on_error=raise_on_error)
        if strict:
            checked_list(result, "results")
            return result  # type: ignore[return-value]
        return result or {}

    def search_movie_page(
        self,
        query: str,
        *,
        year: str | None = None,
        page: int = 1,
        raise_on_error: bool | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"query": query, "page": page}
        if year:
            params["year"] = year
        strict = self.raise_on_error if raise_on_error is None else bool(raise_on_error)
        result = self._make_request("/search/movie", params, raise_on_error=raise_on_error)
        if strict:
            checked_list(result, "results")
            return result  # type: ignore[return-value]
        return result or {}

    def search_multi_page(
        self,
        query: str,
        *,
        page: int = 1,
        raise_on_error: bool | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"query": query, "page": page}
        strict = self.raise_on_error if raise_on_error is None else bool(raise_on_error)
        result = self._make_request("/search/multi", params, raise_on_error=raise_on_error)
        if strict:
            checked_list(result, "results")
            return result  # type: ignore[return-value]
        return result or {}

    def get_tv_details(
        self,
        tv_id: int,
        *,
        language: str | None = None,
        raise_on_error: bool | None = None,
    ) -> Optional[dict[str, Any]]:
        params: dict[str, Any] = {"append_to_response": "credits,alternative_titles,translations"}
        if language:
            params["language"] = language
        return self._make_request(f"/tv/{tv_id}", params, raise_on_error=raise_on_error)

    def get_tv_season(
        self,
        tv_id: int,
        season_number: int,
        *,
        language: str | None = None,
        raise_on_error: bool | None = None,
    ) -> Optional[dict[str, Any]]:
        if language:
            return self._make_request(
                f"/tv/{tv_id}/season/{season_number}",
                {"language": language},
                raise_on_error=raise_on_error,
            )
        return self._make_request(f"/tv/{tv_id}/season/{season_number}", raise_on_error=raise_on_error)

    def get_movie_details(
        self,
        movie_id: int,
        *,
        language: str | None = None,
        raise_on_error: bool | None = None,
    ) -> Optional[dict[str, Any]]:
        params: dict[str, Any] = {"append_to_response": "credits,alternative_titles,translations"}
        if language:
            params["language"] = language
        return self._make_request(f"/movie/{movie_id}", params, raise_on_error=raise_on_error)

    def get_list(
        self,
        list_id: str | int,
        *,
        page: int = 1,
        raise_on_error: bool | None = None,
    ) -> Optional[dict[str, Any]]:
        """F-064c: 获取 TMDB 公开片单 / 列表条目。"""
        return self._make_request(f"/list/{list_id}", {"page": max(1, int(page))}, raise_on_error=raise_on_error)

    def discover(
        self,
        media_type: str = "tv",
        *,
        raise_on_error: bool | None = None,
        **filters: Any,
    ) -> list[dict[str, Any]]:
        """F-064c: 按排序/评分/年份条件发现热门电影或剧集。"""
        mt = "movie" if str(media_type or "").strip().lower() == "movie" else "tv"
        params = {k: v for k, v in filters.items() if v is not None and v != ""}
        result = self._make_request(f"/discover/{mt}", params, raise_on_error=raise_on_error)
        strict = self.raise_on_error if raise_on_error is None else raise_on_error
        if strict:
            return checked_list(result, "results") if result is not None else []
        return list(result["results"]) if result and isinstance(result.get("results"), list) else []

    def discover_page(
        self,
        media_type: str = "movie",
        *,
        kind: str = "popular",
        page: int = 1,
        year_from: int | None = None,
        year_to: int | None = None,
        original_language: str | None = None,
        genres: list[int] | None = None,
        genre_mode: str = "any",
        min_vote: float | None = None,
        raise_on_error: bool | None = None,
    ) -> dict[str, Any]:
        """F-064c-1 / F-064c-2: 获取 TMDB 榜单分页数据（含年份/语言/类型片/最低评分筛选）。"""
        mt = "movie" if str(media_type or "").strip().lower() == "movie" else "tv"
        k = str(kind or "popular").strip().lower()
        params: dict[str, Any] = {"page": max(1, int(page)), "include_adult": "false"}
        has_filters = any(
            x is not None and x != "" and x != []
            for x in (year_from, year_to, original_language, genres, min_vote)
        )
        if k == "upcoming":
            endpoint = "/movie/upcoming" if mt == "movie" else "/tv/on_the_air"
            if original_language:
                params["with_original_language"] = str(original_language).strip().lower()
            return self._make_request(endpoint, params, raise_on_error=raise_on_error) or {}
        if has_filters or k in ("popular", "top_rated"):
            endpoint = f"/discover/{mt}"
            if k == "top_rated":
                params["sort_by"] = "vote_average.desc"
                params["vote_count.gte"] = 200
            else:
                params["sort_by"] = "popularity.desc"
                if has_filters:
                    params["vote_count.gte"] = 50
            date_field = "primary_release_date" if mt == "movie" else "first_air_date"
            if year_from is not None:
                params[f"{date_field}.gte"] = f"{int(year_from):04d}-01-01"
            if year_to is not None:
                params[f"{date_field}.lte"] = f"{int(year_to):04d}-12-31"
            if original_language:
                params["with_original_language"] = str(original_language).strip().lower()
            if genres:
                sep = "," if str(genre_mode or "any").strip().lower() == "all" else "|"
                params["with_genres"] = sep.join(str(int(g)) for g in genres)
            if min_vote is not None and float(min_vote) > 0:
                params["vote_average.gte"] = round(float(min_vote), 1)
            return self._make_request(endpoint, params, raise_on_error=raise_on_error) or {}
        endpoint = f"/{mt}/popular"
        return self._make_request(endpoint, {"page": max(1, int(page))}, raise_on_error=raise_on_error) or {}

    def get_person_credits(
        self,
        person_id: int,
        *,
        media_type: str = "all",
        raise_on_error: bool | None = None,
    ) -> list[dict[str, Any]]:
        """F-064c: 获取演员/导演关联的影视作品集。"""
        mt = str(media_type or "all").strip().lower()
        endpoint = (
            f"/person/{int(person_id)}/movie_credits"
            if mt == "movie"
            else f"/person/{int(person_id)}/tv_credits"
            if mt == "tv"
            else f"/person/{int(person_id)}/combined_credits"
        )
        result = self._make_request(endpoint, raise_on_error=raise_on_error)
        strict = self.raise_on_error if raise_on_error is None else raise_on_error
        if strict and result is not None:
            checked_list(result, "cast", "crew")
            if any(k in result and not isinstance(result[k], list) for k in ("cast", "crew")):
                raise ValueError("TMDB 作品列表格式错误")
            count_raw(result.get("cast", []) + result.get("crew", []))
        if not isinstance(result, dict):
            return []
        merged: list[dict[str, Any]] = []
        seen: set[tuple[str, int]] = set()
        for bucket in ("cast", "crew"):
            for item in result.get(bucket) or []:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                item_mt = str(item.get("media_type") or ("movie" if mt == "movie" else "tv")).lower()
                if item_mt not in ("movie", "tv"):
                    continue
                key = (item_mt, int(item["id"]))
                if key in seen:
                    continue
                seen.add(key)
                merged.append({**item, "media_type": item_mt})
        if strict and not merged and (result.get("cast") or result.get("crew")):
            raise ValueError("TMDB 作品缺少有效条目")
        return merged
