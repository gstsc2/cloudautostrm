from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any
from urllib.parse import quote, urlparse

from sqlalchemy.orm import Session

from app.core.net_safety import validate_outbound_url
from app.services.system_settings import get_or_create_system_config
from app.thirdparty.douban_client import DoubanClient


logger = logging.getLogger(__name__)

LOGIN_BACKGROUND_CONFIG_KEY = "login_background"

VALID_MODES = ("douban", "custom_url", "solid")
VALID_DOUBAN_CATEGORIES: dict[str, tuple[str, str]] = {
    "movie_hot": ("热门电影", "全部"),
    "movie_top": ("豆瓣高分", "全部"),
    "movie_latest": ("最新电影", "全部"),
    "tv_drama": ("热门剧集", "综合"),
}

DEFAULT_LOGIN_BACKGROUND_CONFIG: dict[str, Any] = {
    "mode": "douban",
    "douban_category": "movie_hot",
    "custom_urls": [],
    "blur_px": 4,
    "overlay_opacity": 0.42,
    "rotate_seconds": 12,
}

_MAX_CUSTOM_URLS = 10
_DOUBAN_CACHE_TTL_S = 6 * 3600.0
_DOUBAN_RETRY_COOLDOWN_S = 120.0
_DOUBAN_CACHE_LOCK = threading.Lock()
_DOUBAN_CACHE: dict[str, tuple[float, list[dict[str, Any]], bool]] = {}
_douban_client = DoubanClient()


def _load_json(payload: str | None) -> dict[str, Any]:
    if not payload:
        return {}
    try:
        data = json.loads(payload)
    except Exception as exc:
        logger.warning("解析 login_background 配置 JSON 失败，回退默认配置：%s", exc)
        return {}
    return data if isinstance(data, dict) else {}


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _clamp_float(val: Any, default: float, lo: float, hi: float) -> float:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return default
    return round(max(lo, min(hi, f)), 2)


def _is_douban_host(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").strip().lower()
    except Exception as exc:
        logger.debug("解析背景图 URL 主机名失败：%s", exc)
        return False
    return host in ("doubanio.com", "douban.com") or host.endswith(".doubanio.com") or host.endswith(".douban.com")


def _wrap_douban_proxy(url: str) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    if text.startswith("/api/media/proxy-image?"):
        return text
    if _is_douban_host(text):
        return f"/api/media/proxy-image?url={quote(text, safe='')}"
    return text


def validate_background_image_url(raw: str) -> str:
    """校验自定义登录页背景图片 URL：支持安全站内相对路径或外链 http(s) 地址。"""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("背景图片 URL 不能为空")
    if len(text) > 2048:
        raise ValueError("背景图片 URL 长度不能超过 2048 字符")
    if text.startswith("/"):
        if text.startswith("//") or ".." in text or "\n" in text or "\r" in text:
            raise ValueError(f"非法站内路径：{text}")
        return text
    return validate_outbound_url(text, resolve_dns=False)


def normalize_login_background_config(raw: dict[str, Any] | None, *, strict: bool = False) -> dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}

    mode = str(src.get("mode") or DEFAULT_LOGIN_BACKGROUND_CONFIG["mode"]).strip().lower()
    if mode not in VALID_MODES:
        if strict:
            raise ValueError(f"不支持的背景模式：{mode}（可选 {'/'.join(VALID_MODES)}）")
        mode = DEFAULT_LOGIN_BACKGROUND_CONFIG["mode"]

    douban_category = str(
        src.get("douban_category") or DEFAULT_LOGIN_BACKGROUND_CONFIG["douban_category"]
    ).strip().lower()
    if douban_category not in VALID_DOUBAN_CATEGORIES:
        if strict:
            raise ValueError(f"不支持的豆瓣榜单分类：{douban_category}")
        douban_category = DEFAULT_LOGIN_BACKGROUND_CONFIG["douban_category"]

    raw_urls = src.get("custom_urls")
    cleaned_urls: list[str] = []
    seen: set[str] = set()
    if isinstance(raw_urls, list):
        for entry in raw_urls:
            s = str(entry or "").strip()
            if not s:
                continue
            try:
                validated = validate_background_image_url(s)
            except ValueError:
                if strict:
                    raise
                continue
            if validated not in seen:
                seen.add(validated)
                cleaned_urls.append(validated)
            if len(cleaned_urls) >= _MAX_CUSTOM_URLS:
                break

    if strict and mode == "custom_url" and not cleaned_urls:
        raise ValueError("自定义图片模式下请至少填写 1 条有效的背景图片 URL")

    return {
        "mode": mode,
        "douban_category": douban_category,
        "custom_urls": cleaned_urls,
        "blur_px": _clamp_int(src.get("blur_px"), DEFAULT_LOGIN_BACKGROUND_CONFIG["blur_px"], 0, 24),
        "overlay_opacity": _clamp_float(
            src.get("overlay_opacity"), DEFAULT_LOGIN_BACKGROUND_CONFIG["overlay_opacity"], 0.10, 0.85
        ),
        "rotate_seconds": _clamp_int(
            src.get("rotate_seconds"), DEFAULT_LOGIN_BACKGROUND_CONFIG["rotate_seconds"], 0, 120
        ),
    }


def get_login_background_config(db: Session) -> dict[str, Any]:
    item = get_or_create_system_config(db, config_key=LOGIN_BACKGROUND_CONFIG_KEY)
    raw = _load_json(item.config_json)
    return normalize_login_background_config(raw, strict=False)


def update_login_background_config(db: Session, *, payload: dict[str, Any]) -> dict[str, Any]:
    item = get_or_create_system_config(db, config_key=LOGIN_BACKGROUND_CONFIG_KEY)
    current = normalize_login_background_config(_load_json(item.config_json), strict=False)
    merged = {**current, **{k: v for k, v in payload.items() if v is not None}}
    normalized = normalize_login_background_config(merged, strict=True)
    item.config_json = json.dumps(normalized, ensure_ascii=False)
    db.flush()
    return normalized


def clear_douban_background_cache() -> None:
    with _DOUBAN_CACHE_LOCK:
        _DOUBAN_CACHE.clear()


def _fetch_douban_posters(category: str, *, force_refresh: bool = False) -> tuple[list[dict[str, Any]], str | None]:
    cat = category if category in VALID_DOUBAN_CATEGORIES else "movie_hot"
    label, sub_cat = VALID_DOUBAN_CATEGORIES[cat]
    now = time.monotonic()

    if not force_refresh:
        with _DOUBAN_CACHE_LOCK:
            cached = _DOUBAN_CACHE.get(cat)
            if cached is not None:
                ts, items, ok = cached
                ttl = _DOUBAN_CACHE_TTL_S if ok else _DOUBAN_RETRY_COOLDOWN_S
                if (now - ts) < ttl:
                    notice = None if ok else "豆瓣海报暂不可达，已自动回退纯色光晕背景"
                    return list(items), notice

    try:
        raw = _douban_client.get_list_data(cat, sub_cat, limit=12, start=0)
    except Exception as exc:
        logger.warning("拉取豆瓣登录页背景海报失败（category=%s）：%s", cat, exc)
        with _DOUBAN_CACHE_LOCK:
            _DOUBAN_CACHE[cat] = (now, [], False)
        return [], "豆瓣海报暂不可达，已自动回退纯色光晕背景"

    data = raw.get("data") if isinstance(raw, dict) else {}
    raw_items = (data or {}).get("items") or []
    posters: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in raw_items:
        if not isinstance(row, dict):
            continue
        pic = row.get("pic") if isinstance(row.get("pic"), dict) else {}
        raw_url = str((pic or {}).get("large") or (pic or {}).get("normal") or "").strip()
        if not raw_url:
            continue
        proxied = _wrap_douban_proxy(raw_url)
        if not proxied or proxied in seen:
            continue
        seen.add(proxied)
        rating_obj = row.get("rating") if isinstance(row.get("rating"), dict) else None
        rating_val = rating_obj.get("value") if rating_obj else None
        posters.append(
            {
                "url": proxied,
                "title": str(row.get("title") or "").strip(),
                "year": str(row.get("year") or "").strip(),
                "rating": float(rating_val) if isinstance(rating_val, (int, float)) else None,
                "source": f"豆瓣 · {label}",
            }
        )
        if len(posters) >= 10:
            break

    ok = len(posters) > 0
    with _DOUBAN_CACHE_LOCK:
        _DOUBAN_CACHE[cat] = (now, posters, ok)
    notice = None if ok else "未获取到可用豆瓣海报，已自动回退纯色光晕背景"
    return posters, notice


def get_public_login_background(db: Session, *, force_refresh: bool = False) -> dict[str, Any]:
    cfg = get_login_background_config(db)
    mode = cfg["mode"]
    items: list[dict[str, Any]] = []
    notice: str | None = None

    if mode == "douban":
        items, notice = _fetch_douban_posters(cfg["douban_category"], force_refresh=force_refresh)
    elif mode == "custom_url":
        for idx, url in enumerate(cfg["custom_urls"]):
            items.append(
                {
                    "url": _wrap_douban_proxy(url),
                    "title": "",
                    "year": "",
                    "rating": None,
                    "source": f"自定义背景 #{idx + 1}",
                }
            )
    return {
        "mode": mode,
        "douban_category": cfg["douban_category"],
        "blur_px": cfg["blur_px"],
        "overlay_opacity": cfg["overlay_opacity"],
        "rotate_seconds": cfg["rotate_seconds"],
        "items": items,
        "notice": notice,
    }
