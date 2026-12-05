from __future__ import annotations

import logging
import time
from typing import Any, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from app.core.net_safety import mask_secrets
from app.core.outbound import apply_outbound_proxies


logger = logging.getLogger(__name__)


class TMDBClient:
    def __init__(self, api_key: str | None = None, *, language: str = "zh-CN"):
        self.api_key = api_key
        self.primary_url = "https://api.tmdb.org/3"
        self.backup_url = "https://api.themoviedb.org/3"
        self.current_url = self.primary_url
        self.language = language

        self.session = requests.Session()
        retries = Retry(
            total=3,
            backoff_factor=0.5,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"],
        )
        adapter = HTTPAdapter(max_retries=retries, pool_connections=20, pool_maxsize=50)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)
        try:
            apply_outbound_proxies(self.session, "tmdb")
        except Exception as exc:
            logger.debug("TMDB apply_outbound_proxies skipped: %s", mask_secrets(exc))

        self._cache: dict[Any, Any] = {}
        self._cache_ttl_seconds = 600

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
                resp = requests.get(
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
            except Exception as exc:
                last_err = mask_secrets(str(exc))
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return False, elapsed_ms, mask_secrets(last_err or "连接超时")

    def _make_request(self, endpoint: str, params: dict[str, Any] | None = None) -> Optional[dict[str, Any]]:
        if not self.is_configured():
            return None

        if params is None:
            params = {}

        params.update({"api_key": self.api_key, "language": self.language, "include_adult": False})

        try:
            from time import time as _now

            cache_key = (endpoint, tuple(sorted((params or {}).items())))
            cached = self._cache.get(cache_key)
            if cached and (_now() - cached[0]) < self._cache_ttl_seconds:
                return cached[1]
        except Exception:
            cache_key = None

        try:
            url = f"{self.current_url}{endpoint}"
            response = self.session.get(url, params=params, timeout=10)
            response.raise_for_status()
            data = response.json()
            try:
                if cache_key is not None:
                    self._cache[cache_key] = (_now(), data)
            except TypeError as exc:
                logger.debug("TMDB cache store skipped: %s", exc)
            return data
        except Exception as e:
            logger.debug("TMDB主地址请求失败: %s", mask_secrets(e))
            if self.current_url == self.primary_url:
                self.current_url = self.backup_url
                try:
                    url = f"{self.current_url}{endpoint}"
                    response = self.session.get(url, params=params, timeout=10)
                    response.raise_for_status()
                    data = response.json()
                    try:
                        if cache_key is not None:
                            self._cache[cache_key] = (_now(), data)
                    except TypeError as exc:
                        logger.debug("TMDB backup cache store skipped: %s", exc)
                    return data
                except Exception as backup_e:
                    logger.error("TMDB备用地址请求也失败: %s", mask_secrets(backup_e))
                    self.current_url = self.primary_url
                    return None
            self.current_url = self.primary_url
            return None

    def search_tv_all(self, query: str, year: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"query": query}
        if year:
            params["first_air_date_year"] = year
        result = self._make_request("/search/tv", params)
        if result and result.get("results"):
            return list(result["results"])
        return []

    def search_movie_all(self, query: str, year: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"query": query}
        if year:
            params["year"] = year
        result = self._make_request("/search/movie", params)
        if result and result.get("results"):
            return list(result["results"])
        return []

    def search_multi(self, query: str) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"query": query}
        result = self._make_request("/search/multi", params)
        if result and result.get("results"):
            return list(result["results"])
        return []

    def search_tv_page(self, query: str, *, year: str | None = None, page: int = 1) -> dict[str, Any]:
        params: dict[str, Any] = {"query": query, "page": page}
        if year:
            params["first_air_date_year"] = year
        return self._make_request("/search/tv", params) or {}

    def search_movie_page(self, query: str, *, year: str | None = None, page: int = 1) -> dict[str, Any]:
        params: dict[str, Any] = {"query": query, "page": page}
        if year:
            params["year"] = year
        return self._make_request("/search/movie", params) or {}

    def search_multi_page(self, query: str, *, page: int = 1) -> dict[str, Any]:
        params: dict[str, Any] = {"query": query, "page": page}
        return self._make_request("/search/multi", params) or {}

    def get_tv_details(self, tv_id: int, *, language: str | None = None) -> Optional[dict[str, Any]]:
        params: dict[str, Any] = {"append_to_response": "credits"}
        if language:
            params["language"] = language
        return self._make_request(f"/tv/{tv_id}", params)

    def get_tv_season(self, tv_id: int, season_number: int, *, language: str | None = None) -> Optional[dict[str, Any]]:
        if language:
            return self._make_request(f"/tv/{tv_id}/season/{season_number}", {"language": language})
        return self._make_request(f"/tv/{tv_id}/season/{season_number}")

    def get_movie_details(self, movie_id: int, *, language: str | None = None) -> Optional[dict[str, Any]]:
        params: dict[str, Any] = {"append_to_response": "credits"}
        if language:
            params["language"] = language
        return self._make_request(f"/movie/{movie_id}", params)

    def get_list(self, list_id: str | int, *, page: int = 1) -> Optional[dict[str, Any]]:
        """F-064c: 获取 TMDB 公开片单 / 列表条目。"""
        return self._make_request(f"/list/{list_id}", {"page": max(1, int(page))})

    def discover(self, media_type: str = "tv", **filters: Any) -> list[dict[str, Any]]:
        """F-064c: 按排序/评分/年份条件发现热门电影或剧集。"""
        mt = "movie" if str(media_type or "").strip().lower() == "movie" else "tv"
        params = {k: v for k, v in filters.items() if v is not None and v != ""}
        result = self._make_request(f"/discover/{mt}", params)
        if result and isinstance(result.get("results"), list):
            return list(result["results"])
        return []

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
            return self._make_request(endpoint, params) or {}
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
            return self._make_request(endpoint, params) or {}
        endpoint = f"/{mt}/popular"
        return self._make_request(endpoint, {"page": max(1, int(page))}) or {}

    def get_person_credits(self, person_id: int, *, media_type: str = "all") -> list[dict[str, Any]]:
        """F-064c: 获取演员/导演关联的影视作品集。"""
        mt = str(media_type or "all").strip().lower()
        endpoint = (
            f"/person/{int(person_id)}/movie_credits"
            if mt == "movie"
            else f"/person/{int(person_id)}/tv_credits"
            if mt == "tv"
            else f"/person/{int(person_id)}/combined_credits"
        )
        result = self._make_request(endpoint)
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
        return merged
