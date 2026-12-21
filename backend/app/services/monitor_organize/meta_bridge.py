"""v3.2.0 外部元数据轻量级桥接层（Bangumi 一级桥 + 豆瓣低频兜底 → TMDB 二次实证）。

设计红线：
1. 仅在 `use_tmdb=True` 且 TMDB 已配置、且 TMDB 一轮未命中或 `tmdb_score < 0.70` 时触发；
2. 零 Alembic 迁移、有界内存 TTL 缓存（正 24h / 负 2h，`maxsize=2048`）、线程安全令牌桶限流与 15 分钟熔断；
3. 严禁伪造非 TMDB ID：仅提取规范外文原名/中文名/年份（剥离 Bangumi 独立季后缀防季模型错位）回灌现有 `_apply_tmdb_stage` 二次实证，仅在 TMDB 实证有效且得分严格更高时采纳；
4. 离线单测安全阀：检测到 `TESTING=1` / `XXM_TESTING=1` / `PYTEST_CURRENT_TEST` 时默认跳过真实外网请求（除非显式注入 `http_client` 或 `allow_in_testing=True`）。
"""

from __future__ import annotations

from collections import OrderedDict
import copy
import logging
import os
import re
import threading
import time
from typing import Any, Callable

import requests

logger = logging.getLogger(__name__)

_BGM_SEARCH_URL = "https://api.bgm.tv/v0/search/subjects"
_DOUBAN_SEARCH_URL = "https://m.douban.com/rexxar/api/v2/search"
_BGM_USER_AGENT = "cloudautostrm/3.2.0"
_DOUBAN_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 14_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/14.0 Mobile/15E148 Safari/604.1"
    ),
    "Referer": "https://m.douban.com/",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_HTTP_TIMEOUT_SEC = 4.0
_POS_TTL_SEC = 24 * 3600.0
_NEG_TTL_SEC = 2 * 3600.0
_CACHE_MAXSIZE = 2048
_DOUBAN_BREAKER_SEC = 900.0
_MIN_HIGH_SCORE = 0.70

_RE_BGM_SEASON_SUFFIX = re.compile(
    r"(?:[\s·:：\-–—]*)"
    r"(?:第\s*[0-9一二两三四五六七八九十]{1,3}\s*[季期部]"
    r"|Season\s*0*\d{1,2}"
    r"|\d{1,2}(?:st|nd|rd|th)\s+Season"
    r"|Part\s*(?:[2-9]|Two|Three|Four|Five|II|III|IV|V)"
    r"|Cour\s*[2-9]"
    r"|S0*[2-9]"
    r"|(?:II|III|IV|V)(?=\s*$))\s*$",
    re.IGNORECASE,
)


class _TokenBucket:
    def __init__(self, *, rate_per_min: float, burst: int) -> None:
        self._rate = float(rate_per_min) / 60.0
        self._burst = float(max(1, int(burst)))
        self._tokens = self._burst
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def allow(self) -> bool:
        with self._lock:
            now = time.monotonic()
            elapsed = max(0.0, now - self._last)
            self._last = now
            self._tokens = min(self._burst, self._tokens + elapsed * self._rate)
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return True
            return False

    def reset(self) -> None:
        with self._lock:
            self._tokens = self._burst
            self._last = time.monotonic()


class _BoundedTTLCache:
    def __init__(self, *, maxsize: int = _CACHE_MAXSIZE) -> None:
        self._maxsize = max(16, int(maxsize))
        self._store: OrderedDict[str, tuple[float, list[tuple[str, int | None]]]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> list[tuple[str, int | None]] | None:
        now = time.monotonic()
        with self._lock:
            item = self._store.get(key)
            if item is None:
                return None
            exp, val = item
            if exp <= now:
                self._store.pop(key, None)
                return None
            self._store.move_to_end(key)
            return list(val)

    def put(self, key: str, value: list[tuple[str, int | None]], *, ttl: float) -> None:
        exp = time.monotonic() + max(1.0, float(ttl))
        with self._lock:
            self._store[key] = (exp, list(value))
            self._store.move_to_end(key)
            while len(self._store) > self._maxsize:
                self._store.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


_BGM_BUCKET = _TokenBucket(rate_per_min=12.0, burst=4)
_DOUBAN_BUCKET = _TokenBucket(rate_per_min=6.0, burst=2)
_BGM_CACHE = _BoundedTTLCache(maxsize=_CACHE_MAXSIZE)
_DOUBAN_CACHE = _BoundedTTLCache(maxsize=_CACHE_MAXSIZE)
_DOUBAN_BREAKER_LOCK = threading.Lock()
_DOUBAN_BREAKER_UNTIL: float = 0.0


def reset_meta_bridge_caches() -> None:
    """清理外部元数据桥接缓存、限流令牌桶与豆瓣熔断器（供测试隔离使用）。"""
    global _DOUBAN_BREAKER_UNTIL
    _BGM_CACHE.clear()
    _DOUBAN_CACHE.clear()
    _BGM_BUCKET.reset()
    _DOUBAN_BUCKET.reset()
    with _DOUBAN_BREAKER_LOCK:
        _DOUBAN_BREAKER_UNTIL = 0.0


def strip_bangumi_season_suffix(title: str) -> str:
    """剥离 Bangumi 独立季条目后缀（如 `第2季`/`第2期`/`Season 2`/`Part 2`），防止 TMDB 季模型错位。"""
    s = str(title or "").strip()
    if not s:
        return ""
    for _ in range(2):
        cleaned = _RE_BGM_SEASON_SUFFIX.sub("", s).strip(" ·:：-–—")
        if not cleaned or cleaned == s:
            break
        s = cleaned
    return s


def _extract_year_4(raw: Any) -> int | None:
    s = str(raw or "").strip()
    if len(s) >= 4 and s[:4].isdigit():
        yv = int(s[:4])
        if 1900 <= yv <= 2100:
            return yv
    return None


def _in_testing_env() -> bool:
    return bool(
        os.environ.get("TESTING") == "1"
        or os.environ.get("XXM_TESTING") == "1"
        or os.environ.get("PYTEST_CURRENT_TEST")
    )


def _is_tmdb_configured(db: Any) -> bool:
    try:
        from sqlalchemy import select
        from app.db.session import worker_read_session
        from app.models.tmdb_setting import TMDBSetting
        from app.services.tmdb_settings import get_tmdb_runtime_config

        with worker_read_session(db) as reader:
            row = reader.scalars(select(TMDBSetting).limit(1)).first()
        if row is None:
            return False
        cfg = get_tmdb_runtime_config(row)
        return bool(str(cfg.get("api_key") or "").strip())
    except Exception as exc:
        logger.debug("meta_bridge tmdb configured check failed: %s", exc)
        return False


def _query_bangumi(query: str, *, http_client: Any = None) -> list[tuple[str, int | None]]:
    ckey = query.strip().lower()
    cached = _BGM_CACHE.get(ckey)
    if cached is not None:
        return cached
    if not _BGM_BUCKET.allow():
        return []
    client = http_client or requests
    try:
        resp = client.post(
            _BGM_SEARCH_URL,
            json={"keyword": query, "filter": {"type": [2, 6]}},
            headers={"User-Agent": _BGM_USER_AGENT, "Accept": "application/json", "Content-Type": "application/json"},
            timeout=_HTTP_TIMEOUT_SEC,
            allow_redirects=False,
        )
        if int(getattr(resp, "status_code", 0) or 0) != 200:
            _BGM_CACHE.put(ckey, [], ttl=_NEG_TTL_SEC)
            return []
        payload = resp.json()
    except Exception as exc:
        logger.debug("meta_bridge bangumi search failed q=%r: %s", query, exc)
        _BGM_CACHE.put(ckey, [], ttl=_NEG_TTL_SEC)
        return []

    rows = payload.get("data") if isinstance(payload, dict) else None
    out: list[tuple[str, int | None]] = []
    seen: set[tuple[str, int | None]] = set()
    if isinstance(rows, list):
        for row in rows[:3]:
            if not isinstance(row, dict):
                continue
            yr = _extract_year_4(row.get("date"))
            for field in ("name_cn", "name"):
                cand = strip_bangumi_season_suffix(str(row.get(field) or ""))
                if cand and (cand.lower(), yr) not in seen:
                    seen.add((cand.lower(), yr))
                    out.append((cand, yr))
    _BGM_CACHE.put(ckey, out, ttl=_POS_TTL_SEC if out else _NEG_TTL_SEC)
    return out


def _open_douban_breaker() -> None:
    global _DOUBAN_BREAKER_UNTIL
    with _DOUBAN_BREAKER_LOCK:
        _DOUBAN_BREAKER_UNTIL = time.monotonic() + _DOUBAN_BREAKER_SEC


def _is_douban_breaker_open() -> bool:
    with _DOUBAN_BREAKER_LOCK:
        return _DOUBAN_BREAKER_UNTIL > time.monotonic()


def _query_douban(query: str, *, http_client: Any = None) -> list[tuple[str, int | None]]:
    ckey = query.strip().lower()
    cached = _DOUBAN_CACHE.get(ckey)
    if cached is not None:
        return cached
    if _is_douban_breaker_open() or not _DOUBAN_BUCKET.allow():
        return []
    client = http_client or requests
    try:
        resp = client.get(
            _DOUBAN_SEARCH_URL,
            params={"q": query, "type": "movie"},
            headers=_DOUBAN_HEADERS,
            timeout=_HTTP_TIMEOUT_SEC,
            allow_redirects=False,
        )
        status = int(getattr(resp, "status_code", 0) or 0)
        if status in (403, 429):
            _open_douban_breaker()
            _DOUBAN_CACHE.put(ckey, [], ttl=_NEG_TTL_SEC)
            return []
        if status != 200:
            _DOUBAN_CACHE.put(ckey, [], ttl=_NEG_TTL_SEC)
            return []
        try:
            payload = resp.json()
        except Exception:
            _open_douban_breaker()
            _DOUBAN_CACHE.put(ckey, [], ttl=_NEG_TTL_SEC)
            return []
    except Exception as exc:
        logger.debug("meta_bridge douban search failed q=%r: %s", query, exc)
        _DOUBAN_CACHE.put(ckey, [], ttl=_NEG_TTL_SEC)
        return []

    if not isinstance(payload, dict):
        _open_douban_breaker()
        _DOUBAN_CACHE.put(ckey, [], ttl=_NEG_TTL_SEC)
        return []
    subjects = payload.get("subjects")
    items = subjects.get("items") if isinstance(subjects, dict) else payload.get("items")
    out: list[tuple[str, int | None]] = []
    seen: set[tuple[str, int | None]] = set()
    if isinstance(items, list):
        for entry in items[:3]:
            if not isinstance(entry, dict):
                continue
            target = entry.get("target") if isinstance(entry.get("target"), dict) else entry
            yr = _extract_year_4(target.get("year") or target.get("release_date"))
            for field in ("title", "original_title"):
                cand = str(target.get(field) or "").strip()
                if cand and (cand.lower(), yr) not in seen:
                    seen.add((cand.lower(), yr))
                    out.append((cand, yr))
    _DOUBAN_CACHE.put(ckey, out, ttl=_POS_TTL_SEC if out else _NEG_TTL_SEC)
    return out


def _apply_candidates_via_tmdb(
    db: Any,
    result: Any,
    parse: Any,
    *,
    candidates: list[tuple[str, int | None]],
    source_label: str,
    media_type_hint: str,
    dir_episode_count: int | None,
    apply_tmdb_fn: Callable[..., Any],
) -> bool:
    orig_title_low = str(getattr(parse, "title", None) or getattr(result, "title", None) or "").strip().lower()
    base_score = float(getattr(result, "tmdb_score", None) or 0.0) if getattr(result, "tmdb_id", None) else 0.0
    best_probe: Any = None
    best_score = base_score
    best_cand = ""

    for cand_title, cand_year in candidates[:4]:
        if cand_title.strip().lower() == orig_title_low and cand_year == getattr(parse, "year", None):
            continue
        probe_res = copy.deepcopy(result)
        probe_res.verified_detail, probe_res.season_years = False, ()
        probe_parse = copy.copy(parse)
        probe_parse.title = cand_title
        probe_res.title = cand_title
        if cand_year is not None and not getattr(probe_parse, "year", None):
            probe_parse.year = cand_year
            probe_res.year = cand_year
        try:
            apply_tmdb_fn(
                db,
                probe_res,
                probe_parse,
                media_type_hint=media_type_hint,
                dir_episode_count=dir_episode_count,
            )
        except Exception as exc:
            logger.debug("meta_bridge tmdb probe failed src=%s cand=%r: %s", source_label, cand_title, exc)
            continue
        p_tid = getattr(probe_res, "tmdb_id", None)
        p_score = float(getattr(probe_res, "tmdb_score", None) or 0.0)
        if getattr(probe_res, "stage", "") == "tmdb" and p_tid and p_score > best_score and p_score >= 0.55:
            best_probe = probe_res
            best_score = p_score
            best_cand = cand_title
            if best_score >= _MIN_HIGH_SCORE:
                break

    if best_probe is None:
        return False

    for attr in ("stage", "media_type", "tmdb_id", "title", "year", "confidence", "tmdb_score", "details",
                 "candidates", "needs_confirm", "verified_detail", "season_years"):
        if hasattr(best_probe, attr):
            setattr(result, attr, getattr(best_probe, attr))
    note = f"外部元数据桥接({source_label}:{best_cand})→TMDB 实证"
    cur_reason = str(getattr(result, "reason", "") or "").strip()
    if note not in cur_reason:
        result.reason = f"{cur_reason}；{note}" if cur_reason else note
    return True


def bridge_low_confidence_with_external_meta(
    db: Any,
    result: Any,
    parse: Any,
    *,
    media_type_hint: str = "auto",
    dir_episode_count: int | None = None,
    apply_tmdb_fn: Callable[..., Any] | None = None,
    use_tmdb: bool = True,
    http_client: Any = None,
    allow_in_testing: bool = False,
) -> bool:
    """在 TMDB 低置信/未命中时通过 Bangumi→豆瓣 轻量桥接规范片名并回灌 TMDB 二次实证。"""
    if not use_tmdb or apply_tmdb_fn is None:
        return False
    if os.environ.get("ENABLE_META_BRIDGE", "1").strip() == "0":
        return False
    cur_score = float(getattr(result, "tmdb_score", None) or 0.0)
    if getattr(result, "stage", "") == "tmdb" and getattr(result, "tmdb_id", None) and cur_score >= _MIN_HIGH_SCORE:
        return False
    query = str(getattr(parse, "title", None) or getattr(result, "title", None) or "").strip()
    if len(query) < 2:
        return False
    if http_client is None:
        if not allow_in_testing and _in_testing_env():
            return False
        if db is None or not _is_tmdb_configured(db):
            return False

    from app.services.monitor_organize.identify import check_identify_budget
    check_identify_budget(db)
    adopted = False
    bgm_cands = _query_bangumi(query, http_client=http_client)
    if bgm_cands:
        adopted = _apply_candidates_via_tmdb(
            db, result, parse, candidates=bgm_cands, source_label="Bangumi",
            media_type_hint=media_type_hint, dir_episode_count=dir_episode_count, apply_tmdb_fn=apply_tmdb_fn,
        )
    if getattr(result, "stage", "") == "tmdb" and getattr(result, "tmdb_id", None) and float(getattr(result, "tmdb_score", None) or 0.0) >= _MIN_HIGH_SCORE:
        return adopted

    check_identify_budget(db)
    db_cands = _query_douban(query, http_client=http_client)
    if db_cands:
        if _apply_candidates_via_tmdb(
            db, result, parse, candidates=db_cands, source_label="豆瓣",
            media_type_hint=media_type_hint, dir_episode_count=dir_episode_count, apply_tmdb_fn=apply_tmdb_fn,
        ):
            adopted = True
    return adopted
