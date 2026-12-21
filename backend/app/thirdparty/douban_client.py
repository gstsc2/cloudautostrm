from __future__ import annotations
from datetime import datetime
import json
import logging
from typing import Any
import requests

from app.core.net_safety import humanize_adapter_error, scrub_sensitive_text
from app.core.outbound import build_proxies
from app.core.subscription_http import checked_list, safe_fetch

logger = logging.getLogger(__name__)
class DoubanClient:
    def __init__(self):
        self.base_url = "https://m.douban.com/rexxar/api/v2"
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 14_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/14.0 Mobile/15E148 Safari/604.1",
                "Referer": "https://m.douban.com/",
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Accept-Encoding": "gzip, deflate",
                "Connection": "keep-alive",
                "Sec-Fetch-Dest": "empty",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Site": "same-origin",
            }
        )

    def get_categories(self) -> dict[str, Any]:
        return {
            "movie_hot": {
                "label": "热门电影",
                "media_type": "movie",
                "subs": ["全部", "华语", "欧美", "韩国", "日本"],
            },
            "movie_latest": {
                "label": "最新电影",
                "media_type": "movie",
                "subs": ["全部", "华语", "欧美", "韩国", "日本"],
            },
            "movie_top": {
                "label": "豆瓣高分",
                "media_type": "movie",
                "subs": ["全部", "华语", "欧美", "韩国", "日本"],
            },
            "movie_underrated": {
                "label": "冷门佳片",
                "media_type": "movie",
                "subs": ["全部", "华语", "欧美", "韩国", "日本"],
            },
            "tv_drama": {
                "label": "最近热门剧集",
                "media_type": "tv",
                "subs": ["综合", "国产剧", "欧美剧", "日剧", "韩剧", "动画", "纪录片"],
            },
            "tv_variety": {
                "label": "最近热门综艺",
                "media_type": "tv",
                "subs": ["综合", "国内", "国外"],
            },
        }

    def get_list_data(self, main_category: str, sub_category: str, *, limit: int = 20, start: int = 0) -> dict[str, Any]:
        try:
            if main_category.startswith("movie_"):
                return self._get_movie_ranking(main_category, sub_category, start=start, limit=limit)
            if main_category.startswith("tv_"):
                return self._get_tv_ranking(main_category, sub_category, start=start, limit=limit)
            return {"success": False, "message": f"不支持的主分类: {main_category}", "data": {"items": []}}
        except Exception as e:
            return {"success": False, "message": f"获取榜单数据失败: {scrub_sensitive_text(str(e))}", "data": {"items": []}}

    def _process_item(self, item: dict[str, Any]) -> dict[str, Any] | None:
        try:
            if not isinstance(item, dict) or item.get("type") == "ad" or item.get("card") == "ad":
                return None
            content = item.get("content")
            subject = content.get("subject") if isinstance(content, dict) else None
            for nested in (item.get("subject"), item.get("target"), subject):
                if isinstance(nested, dict) and (row := self._process_item(nested)):
                    return row
            pic_data = item.get("pic") if isinstance(item.get("pic"), dict) else {}
            cover_raw = item.get("cover")
            cover_url = cover_raw.get("url", "") if isinstance(cover_raw, dict) else (cover_raw if isinstance(cover_raw, str) else "")
            pic_url = str(pic_data.get("normal") or pic_data.get("large") or cover_url or "").strip()
            rating_data = item.get("rating", {}) or {}
            rating = {"value": rating_data.get("value")} if rating_data.get("value") else None
            original_url = item.get("url", "") or item.get("uri", "") or ""
            processed_url = ""
            if original_url:
                if original_url.startswith("douban://douban.com/"):
                    if "/movie/" in original_url:
                        movie_id = original_url.split("/movie/")[-1]
                        processed_url = f"https://movie.douban.com/subject/{movie_id}/"
                    elif "/tv/" in original_url:
                        tv_id = original_url.split("/tv/")[-1]
                        processed_url = f"https://movie.douban.com/subject/{tv_id}/"
                    else:
                        processed_url = original_url
                else:
                    processed_url = original_url

            title = str(item.get("title", "") or "").strip()
            if not title:
                return None

            card_subtitle = str(item.get("card_subtitle", "") or "")
            year_val = str(item.get("year", "") or "").strip()
            if not year_val and len(card_subtitle) >= 4 and card_subtitle[:4].isdigit():
                year_val = card_subtitle[:4]
            return {
                "id": str(item.get("id", "") or ""),
                "title": title,
                "year": year_val,
                "url": processed_url,
                "pic": {"normal": pic_url},
                "rating": rating,
                "card_subtitle": card_subtitle,
            }
        except Exception as exc:
            logger.debug("douban _process_item skipped: %s", exc)
            return None

    def _get_movie_ranking(self, main_category: str, sub_category: str, *, start: int = 0, limit: int = 20) -> dict[str, Any]:
        category_mapping = {
            "movie_hot": {"category": "热门", "default_type": "全部"},
            "movie_latest": {"category": "最新", "default_type": "全部"},
            "movie_top": {"category": "豆瓣高分", "default_type": "全部"},
            "movie_underrated": {"category": "冷门佳片", "default_type": "全部"},
        }
        cat = category_mapping.get(main_category, category_mapping["movie_hot"])

        params: dict[str, Any] = {"start": start, "limit": limit}
        if cat["category"] != "热门":
            params["category"] = cat["category"]
        if sub_category and sub_category != "全部":
            params["type"] = sub_category

        url = f"{self.base_url}/subject/recent_hot/movie"
        primary_err: Exception | None = None
        primary_status: int | None = None
        try:
            proxies = build_proxies("subreq", target_url=url)
            res = safe_fetch(url, session=self.session, proxies=proxies, redirects=3, params=params, timeout=15)
            return self._ranking(res, limit, "items", "subjects")
        except Exception as exc:
            primary_err = exc
            primary_status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
            logger.debug("douban recent_hot/movie failed (%s)", scrub_sensitive_text(str(exc)))
            if primary_status in (403, 429):
                return {
                    "success": False,
                    "status_code": int(primary_status),
                    "message": f"豆瓣电影榜单触发风控或限流（HTTP {primary_status}）：{scrub_sensitive_text(humanize_adapter_error(exc))}",
                    "data": {"items": [], "total": 0},
                }

        # 豆瓣 recent_hot/movie 请求失败（非 403/429 风控）时，自动切至官方 movie/recommend & subject_collection 接口
        fallback, fallback_err = self._get_movie_recommend_fallback(main_category, sub_category, start=start, limit=limit)
        if fallback is not None:
            return fallback

        fb_sc = getattr(fallback_err, "status_code", None) or getattr(getattr(fallback_err, "response", None), "status_code", None)
        has_http_failure = bool(
            primary_status
            or fb_sc
            or isinstance(primary_err, requests.RequestException)
            or isinstance(fallback_err, requests.RequestException)
        )
        err_parts: list[str] = []
        if has_http_failure:
            if primary_err is not None:
                sc_txt = f"HTTP {primary_status} " if primary_status else ""
                err_parts.append(f"主接口({sc_txt}{scrub_sensitive_text(humanize_adapter_error(primary_err))})")
            if fallback_err is not None:
                fb_txt = f"HTTP {fb_sc} " if fb_sc else ""
                err_parts.append(f"备用接口({fb_txt}{scrub_sensitive_text(humanize_adapter_error(fallback_err))})")
        detail_msg = "；".join(err_parts)
        return {
            "success": False,
            "status_code": primary_status or fb_sc,
            "message": f"未能获取有效的豆瓣电影榜单：{detail_msg}" if detail_msg else "未能获取有效的豆瓣电影榜单",
            "data": {"items": [], "total": 0},
        }

    def _get_movie_recommend_fallback(
        self,
        main_category: str,
        sub_category: str,
        *,
        start: int = 0,
        limit: int = 20,
    ) -> tuple[dict[str, Any] | None, Exception | None]:
        sub = str(sub_category or "").strip()
        has_region = bool(sub and sub != "全部")
        req_headers = {
            "Referer": "https://movie.douban.com/explore",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        }
        try:
            if main_category == "movie_latest" and not has_region:
                url = f"{self.base_url}/subject_collection/movie_showing/items"
                params: dict[str, Any] = {"start": start, "count": limit}
            elif main_category == "movie_top" and not has_region:
                url = f"{self.base_url}/subject_collection/movie_top250/items"
                params = {"start": start, "count": limit}
            else:
                url = f"{self.base_url}/movie/recommend"
                selected: dict[str, str] = {}
                tags_parts: list[str] = []
                sort_key = "U"
                if main_category == "movie_latest":
                    cur_year = str(datetime.now().year)
                    selected["年代"] = cur_year
                    tags_parts.append(cur_year)
                elif main_category == "movie_top":
                    sort_key = "S"
                elif main_category == "movie_underrated":
                    tags_parts.append("冷门佳片")
                if has_region:
                    selected["地区"] = sub
                    tags_parts.append(sub)
                params = {
                    "start": start,
                    "count": limit,
                    "sort": sort_key,
                    "tags": ",".join(tags_parts),
                    "selected_categories": json.dumps(selected, ensure_ascii=False),
                }
            proxies = build_proxies("subreq", target_url=url)
            res = safe_fetch(url, session=self.session, proxies=proxies, redirects=3, params=params, headers=req_headers, timeout=15)
            return self._ranking(res, limit, "items", "subject_collection_items"), None
        except Exception as exc:
            logger.warning("douban movie recommend fallback failed cat=%s sub=%s err=%s", main_category, sub_category, scrub_sensitive_text(str(exc)))
            return None, exc

    def _get_tv_ranking(self, main_category: str, sub_category: str, *, start: int = 0, limit: int = 20) -> dict[str, Any]:
        category_mapping = {
            "tv_drama": {"category": "tv", "default_type": "tv"},
            "tv_variety": {"category": "show", "default_type": "show"},
        }
        cat = category_mapping.get(main_category, category_mapping["tv_drama"])

        params: dict[str, Any] = {"start": start, "limit": limit}
        if sub_category:
            params["type"] = self._map_tv_sub_type(main_category, sub_category)
        if cat["category"] != "tv":
            params["category"] = cat["category"]

        url = f"{self.base_url}/subject/recent_hot/tv"
        proxies = build_proxies("subreq", target_url=url)
        res = safe_fetch(url, session=self.session, proxies=proxies, redirects=3, params=params, timeout=30)
        return self._ranking(res, limit, "items", "subjects")

    def _ranking(self, res, limit, *keys):
        res.raise_for_status()
        data = {"items": []} if res.status_code == 304 else res.json()
        items = checked_list(data, *keys)
        processed = []
        for item in items:
            if (row := self._process_item(item)) and row["id"].strip():
                processed.append(row)
                if len(processed) >= limit:
                    break
        if items and not processed:
            raise ValueError("豆瓣榜单缺少有效条目")
        return {"success": True, "message": "获取成功",
                "data": {"items": processed, "total": data.get("total", len(processed))}}

    def _map_tv_sub_type(self, main_category: str, sub_category: str) -> str:
        if main_category == "tv_variety":
            mapping = {"综合": "show", "国内": "show_domestic", "国外": "show_foreign"}
            return mapping.get(sub_category, "show")
        mapping = {
            "综合": "tv",
            "国产剧": "tv_domestic",
            "欧美剧": "tv_american",
            "日剧": "tv_japanese",
            "韩剧": "tv_korean",
            "动画": "tv_animation",
            "纪录片": "tv_documentary",
        }
        return mapping.get(sub_category, "tv")

