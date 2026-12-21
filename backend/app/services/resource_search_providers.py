from __future__ import annotations

from collections import deque
from concurrent.futures import CancelledError
import json
import logging
import os
import random
import re
import threading
import time
from typing import Any

import requests

from app.core import net_safety
from app.core.outbound import build_proxies
from app.core.subscription_http import check_envelope, checked_list, needs_local_dns, safe_fetch
from app.services.drive_type_aliases import (
    KNOWN_DRIVE_TYPES as _KNOWN_DRIVE_TYPES,
    SUPPORTED_CLOUD_TYPES,
    detect_or_normalize_drive_type,
    normalize_drive_type as _normalize_drive_type,
)
from app.services.outbound_probe_coordinator import OutboundBusyError
from app.services.resource_search_builtin import (
    MikanProvider, NetSearchProvider, ProviderResult, SearchProvider, TgWebProvider,
)
from app.services.resource_share_identity import boost_juying_tmdb_matches, build_re0_openapi_params, prioritize_re0_detail_paths


EXTERNAL_TIMEOUT = (15, 200)
logger = logging.getLogger(__name__)

# v2.37.1 / v2.37.11: 带登录态/API Key 第三方资源站点级限流与小时软配额，防掉 Cookie / Cloudflare 拦截 / 封号
# (min_interval_s, max_interval_s, max_requests_per_hour)
_AUTHENTICATED_SITE_LIMITS: dict[str, tuple[float, float, int]] = {
    "juying": (2.5, 4.0, 40),
    "re0": (1.5, 2.6, 80),
}
_JUYING_PERSONAL_KEY_LOCK = threading.Lock()
_JUYING_PERSONAL_DETAIL_LIMIT_DEFAULT = 1
_JUYING_PERSONAL_DEEP_DETAIL_LIMIT_DEFAULT = 2


def _juying_personal_detail_limit(deep: int) -> int:
    env_name = "JUYING_PERSONAL_DEEP_DETAIL_LIMIT" if deep else "JUYING_PERSONAL_DETAIL_LIMIT"
    default_val = _JUYING_PERSONAL_DEEP_DETAIL_LIMIT_DEFAULT if deep else _JUYING_PERSONAL_DETAIL_LIMIT_DEFAULT
    raw = str(os.getenv(env_name) or "").strip()
    if raw:
        try:
            return max(1, min(int(raw), 5))
        except ValueError as exc:
            logger.debug("invalid %s=%r: %s", env_name, raw, exc)
    return default_val
_SITE_RATE_LOCK = threading.Lock()
_SITE_LAST_REQUEST_AT: dict[str, float] = {}
_SITE_HOURLY_HITS: dict[str, deque[float]] = {}
_SITE_PACING_FORCE_IN_TEST = False


def reset_authenticated_site_rate_state() -> None:
    """清空带登录态资源站的限流与配额计数（供单测使用）。"""
    with _SITE_RATE_LOCK:
        _SITE_LAST_REQUEST_AT.clear()
        _SITE_HOURLY_HITS.clear()


_AUTHENTICATED_SITE_LABELS: dict[str, str] = {
    "juying": "聚影",
    "re0": "RE0 影巢",
}


def _check_budget(cfg: dict[str, Any] | None) -> None:
    if not cfg:
        return
    ev = cfg.get("_cancel_event")
    if ev is not None and ev.is_set():
        raise CancelledError()
    dl = cfg.get("_deadline")
    if dl is not None:
        try:
            if time.monotonic() >= float(dl):
                raise OutboundBusyError("本轮搜索总耗时已到上限，已跳过该源")
        except (TypeError, ValueError) as exc:
            logger.debug("invalid search _deadline=%r: %s", dl, exc)


def _budget_sleep(wait_s: float, cfg: dict[str, Any] | None = None) -> None:
    if wait_s <= 0:
        return
    if not cfg or (cfg.get("_cancel_event") is None and cfg.get("_deadline") is None):
        time.sleep(wait_s)
        return
    end = time.monotonic() + wait_s
    while True:
        _check_budget(cfg)
        rem = end - time.monotonic()
        if rem <= 0:
            break
        time.sleep(min(0.05, rem))


def _acquire_lock_bounded(lock: threading.Lock, cfg: dict[str, Any] | None = None) -> None:
    if not cfg or (cfg.get("_cancel_event") is None and cfg.get("_deadline") is None):
        lock.acquire()
        return
    while True:
        _check_budget(cfg)
        if lock.acquire(timeout=0.05):
            return


def _throttle_authenticated_site(site_key: str, cfg: dict[str, Any] | None = None) -> tuple[bool, str]:
    """对带登录态/配额的第三方站点施加进程级最小请求间隔与 1 小时滑动窗口软配额。"""
    _check_budget(cfg)
    key = str(site_key or "").strip().lower()
    site_cfg = _AUTHENTICATED_SITE_LIMITS.get(key)
    if site_cfg is None:
        return True, ""
    min_iv, max_iv, default_hourly_cap = site_cfg
    try:
        hourly_cap = int(os.getenv(f"RESOURCE_SEARCH_{key.upper()}_HOURLY_LIMIT", str(default_hourly_cap)) or default_hourly_cap)
    except ValueError:
        hourly_cap = default_hourly_cap
    hourly_cap = max(1, hourly_cap)
    label = _AUTHENTICATED_SITE_LABELS.get(key, key)

    skip_sleep = (os.getenv("XXM_TESTING") == "1") and (not _SITE_PACING_FORCE_IN_TEST)
    wait_s = 0.0
    with _SITE_RATE_LOCK:
        now = time.monotonic()
        hits = _SITE_HOURLY_HITS.setdefault(key, deque())
        cutoff = now - 3600.0
        while hits and hits[0] < cutoff:
            hits.popleft()
        if len(hits) >= hourly_cap:
            return False, f"{label} 请求已达本小时安全配额上限（{hourly_cap} 次/小时），已自动暂停以防掉登录态或风控"
        last_at = _SITE_LAST_REQUEST_AT.get(key, 0.0)
        if not skip_sleep and last_at > 0:
            interval = random.uniform(min_iv, max_iv)
            elapsed = now - last_at
            if elapsed < interval:
                wait_s = interval - elapsed
        scheduled_at = now + wait_s
        _SITE_LAST_REQUEST_AT[key] = scheduled_at
        hits.append(scheduled_at)

    if wait_s > 0:
        _budget_sleep(wait_s, cfg)
    return True, ""


_URL_OR_PWD_RE = re.compile(r"https?://\S+|[?&]pwd=[^&\s\"'\]}]+", re.I)


def extract_net_search_items(data: Any) -> list[dict[str, Any]] | None:
    """R2-61: 兼容内置聚合（net）四种真实返回形状。

    1. 顶层裸 JSON 数组：`[{taskname, shareurl, type, verify}, ...]`；
    2. 顶层 dict 且 `data`/`items`/`result`/`list` 为数组；
    3. 顶层 dict 含嵌套包装（如 `{"code": 0, "data": {"items": [...]}}`）。
    4. PanSou 按网盘合并的 data.merged_by_type。
    """
    raw_list: list[Any] | None = None
    if isinstance(data, list):
        raw_list = data
    elif isinstance(data, dict):
        if data.get("success") is False or str(data.get("code", 0)) not in ("0", "200", "None"):
            return None
        nested = data.get("data")
        if "data" in data and nested is None:
            return []
        if isinstance(nested, dict) and not nested:
            return []
        if isinstance(nested, dict) and (
            "merged_by_type" in nested
            or (nested.get("total") == 0 and not any(k in nested for k in ("items", "list", "data", "results")))
        ):
            mbt = nested.get("merged_by_type")
            if mbt is None:
                if nested.get("total") == 0 or (isinstance(nested.get("results"), list) and len(nested["results"]) == 0):
                    return []
                return None
            if not isinstance(mbt, dict):
                return None
            from app.services.resource_share_identity import sanitize_share_url

            items = []
            for drive, entries in mbt.items():
                if entries is None:
                    continue
                if not isinstance(entries, list):
                    return None
                for entry in entries:
                    if not isinstance(entry, dict) or not entry.get("url"):
                        continue
                    link = sanitize_share_url(entry["url"])
                    if entry.get("password"):
                        link = sanitize_share_url(f"{link} 提取码：{entry['password']}")
                    note = str(entry.get("note") or "")
                    items.append(dict(shareurl=link, taskname=note.splitlines()[0] if note else "",
                                      content=note, channel=str(entry.get("source") or ""),
                                      datetime=_iso_to_cst(entry.get("datetime") or ""),
                                      drive_type=_normalize_drive_type(drive)))
            return items
        for key in ("data", "items", "result", "list", "results"):
            val = data.get(key)
            if isinstance(val, list):
                raw_list = val
                break
        if raw_list is None:
            for key in ("data", "result"):
                nested = data.get(key)
                if isinstance(nested, dict):
                    for sub_key in ("items", "list", "data", "results"):
                        val = nested.get(sub_key)
                        if isinstance(val, list):
                            raw_list = val
                            break
                if raw_list is not None:
                    break
    if raw_list is None:
        return None

    out: list[dict[str, Any]] = []
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        item = dict(entry)
        raw_type = item.get("drive_type") or item.get("type")
        norm_dt = _normalize_drive_type(str(raw_type)) if raw_type else None
        if norm_dt and norm_dt in _KNOWN_DRIVE_TYPES:
            item["drive_type"] = norm_dt
        out.append(item)
    return out


def _sanitize_provider_error(
    provider_label: str,
    exc_or_msg: Any,
    *,
    key: str = "",
    raw_snippet: str = "",
    error_class: str | None = None,
) -> tuple[str, str, str]:
    """R2-62: 将搜索源技术异常收敛为人话短句，绝不把上游响应体/URL/提取码拼进用户可见文案。"""
    import uuid as _uuid
    from app.core.net_safety import humanize_adapter_error, scrub_sensitive_text

    rid = _uuid.uuid4().hex[:8]
    err_cls = error_class or (type(exc_or_msg).__name__ if isinstance(exc_or_msg, BaseException) else "SearchProviderError")
    raw_detail = (raw_snippet or str(exc_or_msg or "")).strip().replace("\r", " ").replace("\n", " ")[:400]
    raw_detail = scrub_sensitive_text(raw_detail, max_len=400)
    logger.debug(
        "search_provider_error rid=%s source=%s error_class=%s detail=%s",
        rid,
        key or provider_label,
        err_cls,
        raw_detail,
    )

    if isinstance(exc_or_msg, requests.Timeout):
        if key == "cloudsaver":
            sec = int(round(_get_cloudsaver_timeout()[1]))
            return (f"{provider_label} 搜索超过 {sec}s 超时", "timeout", f"rid={rid} {raw_detail}")
        return (f"{provider_label}请求超时", "timeout", f"rid={rid} {raw_detail}")
    if isinstance(exc_or_msg, requests.ConnectionError):
        return (f"{provider_label}连接失败", err_cls, f"rid={rid} {raw_detail}")
    if isinstance(exc_or_msg, requests.HTTPError):
        resp = getattr(exc_or_msg, "response", None)
        code = getattr(resp, "status_code", None)
        msg = f"{provider_label}服务返回 HTTP {code}" if code else f"{provider_label}服务请求失败"
        return (msg, err_cls, f"rid={rid} {raw_detail}")

    human = str(exc_or_msg or "").strip()
    if isinstance(exc_or_msg, BaseException):
        human = humanize_adapter_error(exc_or_msg)
    # 剥离任何可能残余的 URL、提取码、JSON 片段与长括号附注
    human = _URL_OR_PWD_RE.sub("", human)
    if "{" in human or "[" in human:
        human = re.split(r"[\[{]", human, maxsplit=1)[0].strip(" ：:（(；;,")
    human = re.sub(r"\s+", " ", human).strip(" ：:;；,，")
    if not human:
        human = f"{provider_label}不可用"
    elif not human.startswith(provider_label) and len(human) <= 40:
        human = human
    if len(human) > 60:
        human = human[:57].rstrip() + "..."
    return (human, err_cls, f"rid={rid} {raw_detail}")


def _pansou_cloud_type(value: str | None) -> str | None:
    dt = _normalize_drive_type(value)
    if not dt:
        return None

    mapping = {
        "115": "115",
        "123pan": "123",
        "cloud189": "tianyi",
        "baidu": "baidu",
        "quark": "quark",
        "uc": "uc",
        "aliyun": "aliyun",
        "xunlei": "xunlei",
        "cloud139": "mobile",
        "guangya": "guangya",
    }
    return mapping.get(dt)


_PANSOU_MERGED_KEY_ALIASES = {
    "tianyi": ("tianyi", "cloud189", "189"),
    "115": ("115", "pan115", "cloud115"),
    "123": ("123", "pan123", "123pan"),
    "baidu": ("baidu", "baiduPan", "baidupan", "bd"),
    "mobile": ("mobile", "cloud139", "139", "yidong", "caiyun"),
    "aliyun": ("aliyun", "alipan", "ali", "aliyundrive"),
    "xunlei": ("xunlei", "xl"),
    "guangya": ("guangya", "gy"),
}


def _pansou_cloud_types(values: list[str] | None) -> list[str]:
    """将一组项目内部网盘类型映射为 PanSou 的 cloud_types（保序去重）。"""
    out: list[str] = []
    for v in values or []:
        ct = _pansou_cloud_type(v)
        if ct and ct not in out:
            out.append(ct)
    return out


def _pansou_merged_keys(cloud_type: str) -> list[str]:
    keys = list(_PANSOU_MERGED_KEY_ALIASES.get(cloud_type, (cloud_type,)))
    lower = cloud_type.lower()
    if lower not in keys:
        keys.append(lower)
    return keys


# PanSou 默认覆盖的云盘类型（未指定网盘类型时使用）
DEFAULT_PANSOU_CLOUD_TYPES = ("quark", "123", "115", "uc", "tianyi", "aliyun", "xunlei", "baidu", "mobile", "guangya")


def _debug_enabled() -> bool:
    return os.getenv("DEBUG", "0").strip().lower() in {"1", "true", "yes", "y", "on"}


def _mask_secret(value: str, keep: int = 2) -> str:
    v = str(value or "").strip()
    if not v:
        return ""
    if len(v) <= keep:
        return "*" * len(v)
    return v[:keep] + "*" * (len(v) - keep)


def _redact(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            key = str(k).lower()
            if key in {"password", "passwd"}:
                out[k] = "***"
            elif key in {"token", "access_token", "refresh_token", "authorization"}:
                out[k] = _mask_secret(str(v), keep=4)
            elif key in {"cookie", "cookies"}:
                out[k] = "***"
            else:
                out[k] = _redact(v)
        return out
    if isinstance(obj, list):
        return [_redact(x) for x in obj]
    return obj


def _truncate_text(text: str, max_chars: int = 20000) -> str:
    if max_chars <= 0:
        return text
    if len(text) <= max_chars:
        return text
    head = text[: max_chars // 2]
    tail = text[-max_chars // 2 :]
    return f"{head}\n... (truncated, total_chars={len(text)}) ...\n{tail}"


def _log_debug(label: str, payload: Any) -> None:
    if not (_debug_enabled() or logger.isEnabledFor(logging.DEBUG)):
        return
    try:
        text = json.dumps(_redact(payload), ensure_ascii=False, indent=2, default=str)
    except Exception:
        text = repr(_redact(payload))
    msg = f"{label}={_truncate_text(text)}"
    if _debug_enabled():
        logger.info(msg)
    else:
        logger.debug(msg)


def _iso_to_cst(iso_time_str: str) -> str:
    from datetime import datetime, timedelta, timezone
    from email.utils import parsedate_to_datetime

    raw = str(iso_time_str or "").strip()
    if not raw:
        return ""
    try:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            dt = parsedate_to_datetime(raw)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone(timedelta(hours=8)))
        return dt.strftime("%Y-%m-%d %H:%M:%S") if dt.year >= 1970 else ""
    except (ValueError, TypeError, OverflowError, IndexError) as exc:
        logger.debug("Invalid search timestamp: %s", type(exc).__name__)
        return ""


CLOUDSAVER_TIMEOUT = (3.05, 25.0)


def _clamped_timeout(
    default_timeout: tuple[float, float],
    cfg: dict[str, Any] | None = None,
    *,
    max_read: float = 25.0,
) -> tuple[float, float]:
    """将搜索源 HTTP 超时收敛到调用方剩余 `_deadline`（到期或已取消立即短路，绝不保底 1s 续跑）。"""
    _check_budget(cfg)
    conn_t, read_t = float(default_timeout[0]), min(float(default_timeout[1]), float(max_read))
    deadline = (cfg or {}).get("_deadline")
    if deadline is not None:
        try:
            rem = float(deadline) - time.monotonic()
            if rem <= 0.0:
                raise OutboundBusyError("本轮搜索总耗时已到上限，已跳过该源")
            return (max(0.05, min(conn_t, rem, 10.0)), max(0.05, min(read_t, rem)))
        except (TypeError, ValueError) as exc:
            logger.debug("invalid search _deadline=%r: %s", deadline, exc)
    return (max(1.0, min(conn_t, 10.0)), max(1.0, read_t))


def _get_cloudsaver_timeout() -> tuple[float, float]:
    """v2.37.7: CloudSaver 搜索读超时默认 25s，支持 CLOUDSAVER_READ_TIMEOUT_SECONDS 环境变量覆盖。"""
    raw = str(os.getenv("CLOUDSAVER_READ_TIMEOUT_SECONDS", "") or "").strip()
    if raw:
        try:
            v = float(raw)
            if v > 0:
                return (CLOUDSAVER_TIMEOUT[0], max(3.0, min(120.0, v)))
        except ValueError as exc:
            logger.debug("invalid CLOUDSAVER_READ_TIMEOUT_SECONDS=%r: %s", raw, exc)
    return CLOUDSAVER_TIMEOUT


_transport = threading.local()


def _search_session(proxies):
    """Reuse bounded per-worker connections only, never cookies or credentials."""
    signature = tuple(sorted((proxies or {}).items()))
    if getattr(_transport, "signature", None) != signature:
        if hasattr(_transport, "adapter"):
            _transport.adapter.close()
        _transport.adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=2)
        _transport.signature = signature
    session = requests.Session()
    session.proxies.update(proxies or {})
    for scheme in ("https://", "http://"):
        session.mount(scheme, _transport.adapter)
    return session


class CloudSaverClient:
    def __init__(self, server: str, *, proxies: dict[str, str] | None = None):
        self.server = server.rstrip("/")
        self.session = _search_session(proxies)
        self.session.headers.update({"Content-Type": "application/json"})

    def set_auth(self, username: str, password: str, token: str = "") -> None:
        self.username = username
        self.password = password
        self.token = token
        if token:
            self.session.headers.update({"Authorization": f"Bearer {token}"})
        else:
            self.session.headers.pop("Authorization", None)

    def login(self, *, timeout: tuple[float, float] | None = None, check_active: Any = None) -> dict[str, Any]:
        url = f"{self.server}/api/user/login"
        self.session.headers.pop("Authorization", None)
        _log_debug("[cloudsaver.login] request", {"url": url, "username": self.username})
        res = safe_fetch(
            url, session=self.session, method="POST",
            json={"username": self.username, "password": self.password},
            timeout=timeout or _get_cloudsaver_timeout(), check_active=check_active,
        )
        if res.status_code in (401, 403):
            return {"success": False, "auth_error": True, "message": "CloudSaver 用户名或密码错误"}
        res.raise_for_status()
        data = res.json()
        if data.get("success"):
            token = ((data.get("data") or {}).get("token")) or ""
            self.token = token
            self.session.headers.update({"Authorization": f"Bearer {token}"})
            return {"success": True, "token": token}
        return {"success": False, "auth_error": True, "message": data.get("message") or "CloudSaver 登录失败"}

    def search(
        self,
        keyword: str,
        last_message_id: str = "",
        *,
        timeout: tuple[float, float] | None = None,
        check_active: Any = None,
    ) -> dict[str, Any]:
        url = f"{self.server}/api/search"
        _log_debug("[cloudsaver.search] request", {"url": url, "keyword": keyword, "lastMessageId": last_message_id})
        res = safe_fetch(
            url, session=self.session,
            params={"keyword": keyword, "lastMessageId": last_message_id},
            timeout=timeout or _get_cloudsaver_timeout(), check_active=check_active,
        )
        if res.status_code in (204, 304):
            return {"success": True, "data": []}
        if res.status_code in (401, 403):
            return {"success": False, "auth_error": True, "message": "CloudSaver 认证已过期"}
        if res.status_code >= 429:
            res.raise_for_status()
        data = res.json()
        if data.get("success"):
            if "data" in data and data.get("data") is None:
                return {"success": True, "data": []}
            return {"success": True, "data": checked_list(data, "data")}
        return {"success": False, "message": data.get("message") or "CloudSaver 搜索失败"}

    def auto_login_search(
        self,
        keyword: str,
        *,
        timeout: tuple[float, float] | None = None,
        cfg: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        max_r = max(25.0, _get_cloudsaver_timeout()[1])
        chk = (lambda: _check_budget(cfg)) if cfg is not None else None

        def _hop_to() -> tuple[float, float] | None:
            if cfg is not None:
                return _clamped_timeout(_get_cloudsaver_timeout(), cfg, max_read=max_r)
            return timeout

        if not getattr(self, "token", None):
            r = self.login(timeout=_hop_to(), check_active=chk)
            if not r.get("success"):
                return r
            token = r.get("token") or ""
            search = self.search(keyword, timeout=_hop_to(), check_active=chk)
            if search.get("success"):
                search["new_token"] = token
            return search

        search = self.search(keyword, timeout=_hop_to(), check_active=chk)
        if search.get("success") or not search.get("auth_error"):
            return search
        if not (getattr(self, "username", "") and getattr(self, "password", "")):
            return {"success": False, "auth_error": True, "message": "CloudSaver 令牌已失效，请更新令牌或填写账号密码"}
        r = self.login(timeout=_hop_to(), check_active=chk)
        if not r.get("success"):
            return r
        token = r.get("token") or ""
        search = self.search(keyword, timeout=_hop_to(), check_active=chk)
        if search.get("success"):
            search["new_token"] = token
        return search

    def clean_search_results(self, search_results: Any, keyword: str | None = None) -> list[dict[str, Any]]:
        links: list[dict[str, Any]] = []
        if not isinstance(search_results, list):
            return links
        link_set: set[str] = set()
        keyword = str(keyword or "").strip()

        def _strip_html(text: str) -> str:
            if not text:
                return ""
            t = str(text).replace('<mark class="highlight">', "").replace("</mark>", "")
            return re.sub(r"<[^>]+>", "", t)

        def _title_contains_keyword(title: str) -> bool:
            if not keyword:
                return True
            title = (_strip_html(title) or "").strip()
            if match := re.search(r"(名称|标题)[：:]?(.*)", title, re.DOTALL):
                title = (match.group(2) or "").strip()
            title_norm = re.sub(r"\s+", "", title).lower()
            tokens = [t for t in re.split(r"\s+", keyword) if t]
            return all(re.sub(r"\s+", "", t).lower() in title_norm for t in tokens)

        enable_filter = os.getenv("CLOUDSAVER_TITLE_FILTER", "1").strip() != "0"

        for ch in search_results:
            if not isinstance(ch, dict):
                continue
            channel = ch.get("channel") or ch.get("name") or ""
            for item in (ch.get("list") or []):
                if not isinstance(item, dict):
                    continue
                if enable_filter and not _title_contains_keyword(str(item.get("title") or "")):
                    continue
                title = _strip_html(item.get("title") or "").strip() or ""
                if keyword and not _title_contains_keyword(title):
                    continue
                desc = _strip_html(item.get("desc") or item.get("content") or "").strip() or ""
                tm = item.get("datetime") or item.get("pubDate") or item.get("time") or ""
                if tm:
                    tm = _iso_to_cst(str(tm))
                cloud_links = item.get("cloudLinks") or item.get("cloud_links") or []
                if not isinstance(cloud_links, list):
                    continue
                for cl in cloud_links:
                    if not isinstance(cl, dict):
                        continue
                    from app.services.resource_share_identity import sanitize_share_url

                    url = sanitize_share_url(cl.get("url") or cl.get("link") or "")
                    if not url or url in link_set:
                        continue
                    drive = str(cl.get("cloudType") or cl.get("type") or "").strip().lower()
                    norm_dt = detect_or_normalize_drive_type(drive, url)
                    if drive and norm_dt is None:
                        continue
                    link_set.add(url)
                    links.append(
                        {
                            "shareurl": url,
                            "taskname": title,
                            "content": desc,
                            "datetime": tm,
                            "channel": str(channel),
                            "source": "CloudSaver",
                            "drive_type": norm_dt,
                        }
                    )
        return links


def _extract_retry_after_from_response(resp: Any) -> float | None:
    hdrs = getattr(resp, "headers", None)
    if not hdrs:
        return None
    raw = hdrs.get("Retry-After") if hasattr(hdrs, "get") else None
    if raw is None and hasattr(hdrs, "get"):
        raw = hdrs.get("retry-after")
    if raw is None:
        return None
    try:
        return max(1.0, float(str(raw).strip()))
    except (TypeError, ValueError) as exc:
        logger.debug("parse Retry-After header failed value=%r: %s", raw, exc)
        return None


def _extract_http_error_meta(exc: BaseException) -> tuple[int | None, float | None]:
    resp = getattr(exc, "response", None)
    if resp is not None:
        try:
            code = int(getattr(resp, "status_code", 0) or 0) or None
        except (TypeError, ValueError):
            code = None
        ra = _extract_retry_after_from_response(resp)
        if code == 429 and ra is None:
            ra = 60.0
        return code, ra
    msg = str(exc)
    if "429" in msg:
        return 429, 60.0
    return None, None


class PanSouClient:
    def __init__(self, server: str, *, proxies: dict[str, str] | None = None):
        self.server = server.rstrip("/")
        self.session = _search_session(proxies)

    def search(
        self,
        keyword: str,
        refresh: bool = False,
        *,
        drive_type: str | None = None,
        drive_types: list[str] | None = None,
        raise_on_error: bool = False,
        timeout: tuple[float, float] | None = None,
        check_active: Any = None,
    ) -> list[dict[str, Any]]:
        """按指定网盘类型搜索。

        drive_type 为单一强制类型；drive_types 为候选类型集合（例如已有网盘账号类型）。
        两者均为空时回退到 PanSou 默认支持的全部类型。
        """
        try:
            url = f"{self.server}/api/search"
            wanted = [drive_type] if drive_type else list(drive_types or [])
            cloud_types = _pansou_cloud_types(wanted) or list(DEFAULT_PANSOU_CLOUD_TYPES)
            params = {
                "kw": keyword,
                # PanSou 仅支持逗号拼接的 cloud_types；重复查询参数只会生效第一个
                "cloud_types": ",".join(cloud_types),
                "res": "merge",
                "refresh": bool(refresh),
            }
            res = safe_fetch(
                url, session=self.session, params=params,
                timeout=timeout or _clamped_timeout(EXTERNAL_TIMEOUT), check_active=check_active,
            )
            if getattr(res, "status_code", None) in (204, 304):
                return []
            if raise_on_error:
                res.raise_for_status()
            data = res.json()
            if data.get("code") != 0:
                if raise_on_error:
                    msg = str(data.get("message") or data.get("msg") or f"code={data.get('code')}")
                    raise RuntimeError(f"PanSou 返回异常: {msg}")
                return []
            data_obj = data.get("data")
            if not isinstance(data_obj, dict):
                raise ValueError("PanSou 缺少有效的网盘分组")
            if not data_obj:
                return []
            merged = data_obj.get("merged_by_type")
            if merged is None:
                total = data_obj.get("total")
                results_list = data_obj.get("results")
                if total == 0 or (isinstance(results_list, list) and len(results_list) == 0):
                    return []
                raise ValueError("PanSou 缺少有效的网盘分组")
            if not isinstance(merged, dict) or not all(v is None or isinstance(v, list) for v in merged.values()):
                raise ValueError("PanSou 缺少有效的网盘分组")
            items: list[Any] = []
            # 按请求的每个类型汇总结果，并保留归一化 drive_type
            for ct in cloud_types:
                norm_ct = _normalize_drive_type(ct)
                for k in _pansou_merged_keys(ct):
                    if isinstance(merged.get(k), list):
                        for entry in (merged.get(k) or []):
                            if isinstance(entry, dict):
                                tagged = dict(entry)
                                tagged.setdefault("drive_type", norm_ct)
                                items.append(tagged)
                        break
            return self.format_search_results(items)
        except Exception as exc:
            logger.debug("format_search_results failed: %s", exc)
            if raise_on_error:
                raise
            return []

    def format_search_results(self, search_results: Any) -> list[dict[str, Any]]:
        if not isinstance(search_results, list):
            return []
        pattern = r"^(.*?)(?:[【\[]?(?:简介|介绍|描述)[】\]]?[:：]?)?(.*)$"
        out: list[dict[str, Any]] = []
        link_set: set[str] = set()
        from app.services.resource_share_identity import sanitize_share_url

        for item in search_results:
            if not isinstance(item, dict):
                continue
            url = sanitize_share_url(item.get("url") or "")
            if not url or url in link_set:
                continue
            note = str(item.get("note") or "")
            tm = str(item.get("datetime") or "")
            if tm:
                tm = _iso_to_cst(tm)
            m = re.search(pattern, note, re.DOTALL)
            title = (m.group(1) if m else note).strip()
            content = (m.group(2) if m else "").strip()
            link_set.add(url)
            norm_dt = detect_or_normalize_drive_type(item.get("drive_type") or item.get("type"), url)
            out.append(
                {
                    "shareurl": url,
                    "taskname": title,
                    "content": content,
                    "datetime": tm,
                    "channel": str(item.get("source") or ""),
                    "source": "PanSou",
                    "drive_type": norm_dt,
                }
            )
        return out


class CloudSaverProvider(SearchProvider):
    key = "cloudsaver"
    display_name = "CloudSaver"
    config_fields = ("server", "username")
    secret_fields = ("password", "token")
    public_fields = ("server", "username")

    def search(
        self,
        keyword: str,
        deep: int,
        *,
        drive_type: str | None = None,
        drive_types: list[str] | None = None,
        config: dict[str, Any] | None = None,
    ) -> ProviderResult:
        import time as _t

        started = _t.monotonic()
        try:
            cfg = config or {}
            _check_budget(cfg)
            server = str(cfg.get("server") or "").strip()
            username = str(cfg.get("username") or "").strip()
            password = str(cfg.get("password") or "")
            token = str(cfg.get("token") or "")
            if not (server and (token or (username and password))):
                return ProviderResult(error="未配置服务地址或账号密码/令牌", error_class="InvalidConfig", elapsed_ms=0)
            proxies = build_proxies("subreq", target_url=server, override_cfg=cfg.get("_outbound_proxy_cfg"))
            cs = CloudSaverClient(server, proxies=proxies)
            cs.set_auth(username=username, password=password, token=token)
            search = cs.auto_login_search(keyword.lower(), cfg=cfg)
            elapsed = int((_t.monotonic() - started) * 1000)
            if not search.get("success"):
                raw_err = str(search.get("message") or search.get("error") or "认证失败或服务不可用")
                is_auth = bool(search.get("auth_error")) or any(
                    tok in raw_err.lower() for tok in ("密码", "用户名", "认证", "未授权", "登录失败", "unauthorized", "token")
                )
                err_msg, err_cls, dbg = _sanitize_provider_error(
                    self.display_name, raw_err, key=self.key, raw_snippet=raw_err,
                    error_class="AuthFailed" if is_auth else None,
                )
                return ProviderResult(error=err_msg, error_class=err_cls, detail_debug=dbg, elapsed_ms=elapsed)
            new_token = str(search.get("new_token") or "") or None
            _log_debug("[cloudsaver.search] raw_data", search.get("data"))
            results = cs.clean_search_results(search.get("data"), keyword=keyword.lower())
            _log_debug("[cloudsaver.search] cleaned_results", {"count": len(results), "items": results[:20]})
            return ProviderResult(items=results, new_token=new_token, elapsed_ms=elapsed)
        except CancelledError:
            raise
        except OutboundBusyError:
            return ProviderResult(error="本轮搜索总耗时已到上限，已跳过该源", error_class="Busy", elapsed_ms=int((_t.monotonic() - started) * 1000))
        except Exception as exc:
            elapsed = int((_t.monotonic() - started) * 1000)
            sc, ra = _extract_http_error_meta(exc)
            err_msg, err_cls, dbg = _sanitize_provider_error(self.display_name, exc, key=self.key)
            return ProviderResult(
                error=err_msg,
                error_class=err_cls,
                detail_debug=dbg,
                elapsed_ms=elapsed,
                status_code=sc,
                retry_after_seconds=ra,
            )


class PanSouProvider(SearchProvider):
    key = "pansou"
    display_name = "PanSou"
    config_fields = ("server",)
    public_fields = ("server",)

    def search(
        self,
        keyword: str,
        deep: int,
        *,
        drive_type: str | None = None,
        drive_types: list[str] | None = None,
        config: dict[str, Any] | None = None,
    ) -> ProviderResult:
        import time as _t

        started = _t.monotonic()
        try:
            cfg = config or {}
            _check_budget(cfg)
            server = str(cfg.get("server") or "").strip()
            if not server:
                return ProviderResult(error="未配置 PanSou 服务地址", error_class="InvalidConfig", elapsed_ms=0)
            proxies = build_proxies("subreq", target_url=server, override_cfg=cfg.get("_outbound_proxy_cfg"))
            ps = PanSouClient(server, proxies=proxies)
            items = ps.search(
                keyword.lower(),
                refresh=deep == 1,
                drive_type=drive_type,
                drive_types=drive_types,
                raise_on_error=True,
                timeout=_clamped_timeout(EXTERNAL_TIMEOUT, cfg, max_read=25.0),
                check_active=lambda: _check_budget(cfg),
            )
            elapsed = int((_t.monotonic() - started) * 1000)
            return ProviderResult(items=items, elapsed_ms=elapsed)
        except CancelledError:
            raise
        except OutboundBusyError:
            return ProviderResult(error="本轮搜索总耗时已到上限，已跳过该源", error_class="Busy", elapsed_ms=int((_t.monotonic() - started) * 1000))
        except Exception as exc:
            elapsed = int((_t.monotonic() - started) * 1000)
            sc, ra = _extract_http_error_meta(exc)
            err_msg, err_cls, dbg = _sanitize_provider_error(self.display_name, exc, key=self.key)
            return ProviderResult(
                error=err_msg,
                error_class=err_cls,
                detail_debug=dbg,
                elapsed_ms=elapsed,
                status_code=sc,
                retry_after_seconds=ra,
            )


from app.services.resource_search_xml import (  # noqa: F401
    MAGNET_RSS_PRESETS,
    _RE0_MEDIA_HREF_RE,
    _RE0_PWD_NEAR_RE,
    _RE0_SHARE_URL_RE,
    _format_bytes_human,
    append_extract_code as _append_extract_code,
    extract_re0_links_from_html as _extract_re0_links_from_html_impl,
    is_cloudflare_challenge_response,
    juying_resource_to_item as _juying_resource_to_item_impl,
    looks_like_cookie_header,
    parse_xml_magnet_items as _parse_xml_magnet_items_impl,
)


def _juying_resource_to_item(res: dict[str, Any], *, movie_title: str = "", source_label: str = "聚影（jying.top）") -> dict[str, Any] | None:
    return _juying_resource_to_item_impl(res, movie_title=movie_title, source_label=source_label, iso_to_cst=_iso_to_cst)


def _extract_re0_links_from_html(html_text: str, *, page_title: str = "", source_label: str = "RE0 / 影巢 (re0.me)") -> list[dict[str, Any]]:
    return _extract_re0_links_from_html_impl(html_text, page_title=page_title, source_label=source_label, iso_to_cst=_iso_to_cst)


def _parse_xml_magnet_items(xml_text: str, *, source_label: str, keyword: str = "", filter_by_keyword: bool = False) -> list[dict[str, Any]]:
    return _parse_xml_magnet_items_impl(
        xml_text,
        source_label=source_label,
        keyword=keyword,
        filter_by_keyword=filter_by_keyword,
        iso_to_cst=_iso_to_cst,
    )


def _provider_drive_allowed(
    drive_type: str | None,
    drive_types: list[str] | None,
    allowed: set[str],
) -> bool:
    """判断本次请求的网盘范围是否与搜索源适用范围存在交集（无交集时直接短路不发 HTTP 请求）。"""
    if not allowed:
        return True
    requested: set[str] = set()
    if drive_types:
        for x in drive_types:
            dt = _normalize_drive_type(x)
            if dt:
                requested.add(dt)
    if drive_type:
        dt = _normalize_drive_type(drive_type)
        if dt:
            requested.add(dt)
    if not requested:
        return True
    return bool(requested & allowed)


def _effective_provider_scopes(provider: SearchProvider, config: dict[str, Any] | None) -> set[str]:
    cfg = config or {}
    if "drive_scopes" in cfg and isinstance(cfg.get("drive_scopes"), list):
        raw = cfg.get("drive_scopes") or []
    else:
        raw = list(getattr(provider, "default_drive_scopes", ()) or ())
    out = {_normalize_drive_type(str(x)) for x in raw if str(x or "").strip()}
    out.discard(None)
    return {x for x in out if x in _KNOWN_DRIVE_TYPES}


class TorznabProvider(SearchProvider):
    """v2.36.0: 标准 Torznab 磁力搜索源（对接 Prowlarr / Jackett / BT 索引器）。"""

    key = "torznab"
    display_name = "Torznab 磁力源"
    default_enabled = False
    config_fields = ("server",)
    secret_fields = ("token",)
    public_fields = ("server",)
    default_drive_scopes = ("115", "magnet")

    def search(
        self,
        keyword: str,
        deep: int,
        *,
        drive_type: str | None = None,
        drive_types: list[str] | None = None,
        config: dict[str, Any] | None = None,
    ) -> ProviderResult:
        import time as _t

        started = _t.monotonic()
        scopes = _effective_provider_scopes(self, config)
        if not _provider_drive_allowed(drive_type, drive_types, scopes):
            return ProviderResult(items=[], elapsed_ms=0)
        cfg = config or {}
        server = str(cfg.get("server") or "").strip().rstrip("/")
        apikey = str(cfg.get("token") or "").strip()
        if not server:
            return ProviderResult(error="未配置 Torznab 服务地址（如 Prowlarr/Jackett API）", elapsed_ms=0)
        try:
            _check_budget(cfg)
            params: dict[str, Any] = {"t": "search", "q": keyword, "limit": 50 if deep else 30}
            if apikey:
                params["apikey"] = apikey
            proxies = build_proxies("subreq", target_url=server, override_cfg=cfg.get("_outbound_proxy_cfg"))
            r, body_bytes = net_safety.safe_http_request_bounded(
                requests,
                "GET",
                server,
                params=params,
                proxies=proxies,
                timeout=_clamped_timeout((10.0, 25.0), cfg, max_read=25.0),
                max_bytes=10 * 1024 * 1024,
                max_redirects=0,
                allow_loopback=None,
                resolve_dns=needs_local_dns(server, proxies),
                check_active=lambda: _check_budget(cfg),
            )
            if r.status_code in (204, 304):
                return ProviderResult(items=[], status_code=r.status_code)
            if r.status_code in (401, 403):
                return ProviderResult(
                    error="Torznab API Key 无效或无权限",
                    error_class="AuthFailed",
                    elapsed_ms=int((_t.monotonic() - started) * 1000),
                    status_code=r.status_code,
                )
            r.raise_for_status()
            xml_text = body_bytes.decode(r.encoding or "utf-8", errors="replace")
            m_err = re.search(r"<error\b[^>]*code=[\"']?(\d+)", xml_text[:2048], re.I)
            if m_err:
                err_code = int(m_err.group(1))
                elapsed = int((_t.monotonic() - started) * 1000)
                if 100 <= err_code < 200:
                    return ProviderResult(error="Torznab API Key 无效或未授权", error_class="AuthFailed", elapsed_ms=elapsed, status_code=r.status_code)
                if 200 <= err_code < 300:
                    return ProviderResult(items=[], elapsed_ms=elapsed, status_code=r.status_code)
                return ProviderResult(error="Torznab 接口返回异常响应", error_class="InvalidResponse", elapsed_ms=elapsed, status_code=r.status_code)
            items = _parse_xml_magnet_items(xml_text, source_label=self.display_name, keyword=keyword, filter_by_keyword=False)
            elapsed = int((_t.monotonic() - started) * 1000)
            return ProviderResult(items=items, elapsed_ms=elapsed, status_code=r.status_code)
        except CancelledError:
            raise
        except OutboundBusyError:
            return ProviderResult(error="本轮搜索总耗时已到上限，已跳过该源", error_class="Busy", elapsed_ms=int((_t.monotonic() - started) * 1000))
        except Exception as exc:
            elapsed = int((_t.monotonic() - started) * 1000)
            sc, ra = _extract_http_error_meta(exc)
            err_msg, err_cls, dbg = _sanitize_provider_error(self.display_name, exc, key=self.key)
            return ProviderResult(
                error=err_msg,
                error_class=err_cls,
                detail_debug=dbg,
                elapsed_ms=elapsed,
                status_code=sc,
                retry_after_seconds=ra,
            )


class MagnetRssProvider(SearchProvider):
    """v2.36.0: 磁力 RSS/Atom 聚合源（支持 DMHY/Nyaa/AcgnX 及任意多条自定义 BT RSS 地址）。"""

    key = "magnet_rss"
    display_name = "磁力 RSS 聚合"
    default_enabled = False
    config_fields = ("server",)
    public_fields = ("server",)
    default_drive_scopes = ("115", "magnet")

    def search(
        self,
        keyword: str,
        deep: int,
        *,
        drive_type: str | None = None,
        drive_types: list[str] | None = None,
        config: dict[str, Any] | None = None,
    ) -> ProviderResult:
        import time as _t
        from urllib.parse import quote_plus

        started = _t.monotonic()
        scopes = _effective_provider_scopes(self, config)
        if not _provider_drive_allowed(drive_type, drive_types, scopes):
            return ProviderResult(items=[], elapsed_ms=0)
        cfg = config or {}
        raw_feeds = str(cfg.get("server") or "").strip()
        feed_urls = [u.strip() for u in re.split(r"[\r\n,;]+", raw_feeds) if u.strip().startswith(("http://", "https://"))]
        if not feed_urls:
            return ProviderResult(error="未配置磁力 RSS 地址（支持换行或逗号分隔多条地址）", elapsed_ms=0)

        merged: list[dict[str, Any]] = []
        errors: list[Exception] = []
        ok_feeds = 0
        budget_hit = False
        last_status_code: int | None = None
        last_retry_after: float | None = None
        seen: set[str] = set()
        encoded_q = quote_plus(str(keyword or "").strip())

        for raw_url in feed_urls[:10]:
            try:
                _check_budget(cfg)
            except OutboundBusyError:
                budget_hit = True
                break
            has_placeholder = "{q}" in raw_url
            target_url = raw_url.replace("{q}", encoded_q) if has_placeholder else raw_url
            try:
                proxies = build_proxies("subreq", target_url=target_url, override_cfg=cfg.get("_outbound_proxy_cfg"))
                r, body_bytes = net_safety.safe_http_request_bounded(
                    requests,
                    "GET",
                    target_url,
                    headers={"User-Agent": "Mozilla/5.0 (compatible; cloudautostrm/2.36)"},
                    proxies=proxies,
                    timeout=_clamped_timeout((10.0, 20.0), cfg, max_read=20.0),
                    max_bytes=10 * 1024 * 1024,
                    max_redirects=0,
                    allow_loopback=None,
                    resolve_dns=needs_local_dns(target_url, proxies),
                    check_active=lambda: _check_budget(cfg),
                )
                if r.status_code in (204, 304):
                    last_status_code = r.status_code
                    ok_feeds += 1
                    continue
                last_status_code = r.status_code
                r.raise_for_status()
                xml_text = body_bytes.decode(r.encoding or "utf-8", errors="replace")
                parsed = _parse_xml_magnet_items(
                    xml_text,
                    source_label=self.display_name,
                    keyword=keyword,
                    filter_by_keyword=(not has_placeholder),
                )
                ok_feeds += 1
                for it in parsed:
                    ck = str(it.get("shareurl") or "").split("&")[0].lower()
                    if ck and ck not in seen:
                        seen.add(ck)
                        merged.append(it)
            except CancelledError:
                raise
            except OutboundBusyError:
                budget_hit = True
                break
            except Exception as exc:
                sc, ra = _extract_http_error_meta(exc)
                if sc is not None:
                    last_status_code = sc
                if ra is not None:
                    last_retry_after = ra
                errors.append(exc)
                logger.debug("magnet_rss feed failed: %s", type(exc).__name__)

        elapsed = int((_t.monotonic() - started) * 1000)
        if ok_feeds > 0:
            return ProviderResult(items=merged, elapsed_ms=elapsed, status_code=200 if merged else (last_status_code or 200))
        if budget_hit and not errors:
            return ProviderResult(items=[], error="本轮搜索总耗时已到上限，已跳过该源", error_class="Busy", elapsed_ms=elapsed)
        if errors:
            err_msg, _cls, dbg = _sanitize_provider_error(self.display_name, errors[0], key=self.key)
            return ProviderResult(
                items=[],
                error=f"磁力 RSS 全部拉取失败（{len(errors)}/{len(feed_urls)}）：{err_msg}",
                error_class="FeedFetchError",
                detail_debug=dbg,
                elapsed_ms=elapsed,
                status_code=last_status_code,
                retry_after_seconds=last_retry_after,
            )
        return ProviderResult(items=merged, elapsed_ms=elapsed, status_code=last_status_code)


DEFAULT_JUYING_SERVER = "https://www.jying.top"


def _juying_fetch_detail_items(
    movies: list[dict[str, Any]],
    *,
    url_tpl: str,
    headers: dict[str, str],
    proxies: dict[str, str] | None,
    cfg: dict[str, Any],
    append_fn: Any,
) -> None:
    """US-P0-01 / US-P0-03: 聚影详情扇出逐跳隔离，404 静默跳过，超时/429/预算到期中止但保留已获链接。"""
    for mv in movies:
        if not isinstance(mv, dict) or not mv.get("id"):
            continue
        try:
            ok_sub, _ = _throttle_authenticated_site("juying", cfg=cfg)
            if not ok_sub:
                break
            mid = mv["id"]
            mtitle = str(mv.get("title") or "").strip()
            rr = safe_fetch(
                url_tpl.format(mid=mid),
                headers=headers,
                proxies=proxies,
                timeout=_clamped_timeout((8.0, 12.0), cfg, max_read=12.0),
                check_active=lambda: _check_budget(cfg),
            )
            if rr.status_code in (204, 304, 404):
                continue
            if rr.status_code in (401, 403, 429):
                logger.warning("juying detail hit status=%s, aborting fan-out", rr.status_code)
                break
            rr.raise_for_status()
            for res in _checked_search_list(rr.json(), "resources"):
                append_fn(res, movie_title=mtitle)
        except CancelledError:
            raise
        except OutboundBusyError as busy_exc:
            logger.debug("juying detail budget reached mid=%s err=%s", mv.get("id"), busy_exc)
            break
        except Exception as sub_exc:
            logger.debug("juying detail skipped mid=%s err=%s", mv.get("id"), type(sub_exc).__name__)
            break


class JuyingProvider(SearchProvider):
    """v2.36.2: 聚影（https://www.jying.top/）115 及多网盘资源搜索源。

    支持聚影官方两种鉴权模式：
    1. 个人只读 API Key 模式（仅填 `token` -> 请求头 `X-API-Key`，调 `/api/read/v1/movies/` + `/api/read/v1/movie/{id}/resources/`）；
    2. 开发者聚合模式（同时填 `username` 作为 `X-App-Id` 与 `token` 作为 `X-App-Key`，调 `/api/dev/search/aggregate/`）。
    """

    key = "juying"
    display_name = "聚影（jying.top）"
    default_enabled = False
    config_fields = ("server", "username")
    secret_fields = ("token",)
    public_fields = ("server", "username")
    default_drive_scopes = ("115", "magnet")

    def search(
        self,
        keyword: str,
        deep: int,
        *,
        drive_type: str | None = None,
        drive_types: list[str] | None = None,
        config: dict[str, Any] | None = None,
    ) -> ProviderResult:
        import time as _t

        started = _t.monotonic()
        scopes = _effective_provider_scopes(self, config)
        if not _provider_drive_allowed(drive_type, drive_types, scopes):
            return ProviderResult(items=[], elapsed_ms=0)
        cfg = config or {}
        raw_server = str(cfg.get("server") or DEFAULT_JUYING_SERVER).strip().rstrip("/") or DEFAULT_JUYING_SERVER
        try:
            proxies = resolve_juying_proxies(raw_server, override_cfg=cfg.get("_outbound_proxy_cfg"))
            server = net_safety.validate_outbound_url(raw_server, resolve_dns=needs_local_dns(raw_server, proxies)).rstrip("/")
        except ValueError as exc:
            return ProviderResult(error=f"聚影站点地址不合法：{exc}", error_class="InvalidConfig", elapsed_ms=0)
        app_id = str(cfg.get("username") or "").strip()
        api_key = str(cfg.get("token") or "").strip()
        if not api_key:
            return ProviderResult(
                error="未配置聚影 API Key（请在「设置 → 资源搜索 → 聚影（jying.top）」填入个人 X-API-Key）",
                error_class="InvalidConfig",
                elapsed_ms=0,
            )

        base_headers = {"User-Agent": "Mozilla/5.0 (compatible; cloudautostrm/2.36)", "Accept": "application/json"}
        items: list[dict[str, Any]] = []
        seen_urls: set[str] = set()

        def _append_res(res: dict[str, Any], movie_title: str = "") -> None:
            it = _juying_resource_to_item(res, movie_title=movie_title, source_label=self.display_name)
            if not it:
                return
            u = str(it.get("shareurl") or "").strip()
            if u and u not in seen_urls:
                seen_urls.add(u)
                items.append(it)

        try:
            ok_quota, quota_err = _throttle_authenticated_site("juying", cfg=cfg)
            if not ok_quota:
                return ProviderResult(
                    error=quota_err,
                    error_class="LocalQuotaPaused",
                    elapsed_ms=int((_t.monotonic() - started) * 1000),
                )
            if app_id:
                headers = {**base_headers, "X-App-Id": app_id, "X-App-Key": api_key}
                agg_params = {"q": keyword, "source": "all", "fuzzy": "true", "local_limit": 12 if deep else 8, "pansou_limit": 30 if deep else 20}
                if cfg.get("_tmdb_id"):
                    agg_params["tmdb_id"] = int(cfg["_tmdb_id"])
                r = safe_fetch(
                    f"{server}/api/dev/search/aggregate/", params=agg_params, headers=headers,
                    proxies=proxies, timeout=_clamped_timeout(EXTERNAL_TIMEOUT, cfg), check_active=lambda: _check_budget(cfg),
                )
                if r.status_code == 429:
                    ra = _extract_retry_after_from_response(r) or 60.0
                    return ProviderResult(error="聚影接口触发频率限制（HTTP 429），已自动暂停本次检索", error_class="RateLimited", elapsed_ms=int((_t.monotonic() - started) * 1000), status_code=429, retry_after_seconds=ra)
                if r.status_code in (401, 403):
                    return ProviderResult(error="聚影开发者凭据（X-App-Id / X-App-Key）无效或已撤销", error_class="AuthFailed", elapsed_ms=int((_t.monotonic() - started) * 1000))
                if r.status_code in (204, 304, 404):
                    return ProviderResult(items=[], elapsed_ms=int((_t.monotonic() - started) * 1000), status_code=r.status_code)
                r.raise_for_status()
                body = r.json()
                _checked_search_list(body, "resources", "movies")
                for res in body.get("resources") or []:
                    _append_res(res)
                if not items:
                    top_mvs = boost_juying_tmdb_matches(body.get("movies") or [], cfg.get("_tmdb_id"))[: (4 if deep else 3)]
                    _juying_fetch_detail_items(top_mvs, url_tpl=f"{server}/api/dev/movie/{{mid}}/resources/", headers=headers, proxies=proxies, cfg=cfg, append_fn=_append_res)
            else:
                detail_limit = _juying_personal_detail_limit(deep)
                headers = {**base_headers, "X-API-Key": api_key}
                _acquire_lock_bounded(_JUYING_PERSONAL_KEY_LOCK, cfg)
                try:
                    r = safe_fetch(
                        f"{server}/api/read/v1/movies/",
                        params={"q": keyword, "page_size": max(detail_limit + 1, 4 if deep else 2)},
                        headers=headers,
                        proxies=proxies,
                        timeout=_clamped_timeout(EXTERNAL_TIMEOUT, cfg),
                        check_active=lambda: _check_budget(cfg),
                    )
                    if r.status_code == 429:
                        ra = _extract_retry_after_from_response(r) or 60.0
                        return ProviderResult(
                            error="聚影接口触发频率限制（HTTP 429），已自动暂停本次检索",
                            error_class="RateLimited",
                            elapsed_ms=int((_t.monotonic() - started) * 1000),
                            status_code=429,
                            retry_after_seconds=ra,
                        )
                    if r.status_code == 401:
                        return ProviderResult(
                            error="聚影个人 API Key 无效或已撤销，请前往 jying.top 个人中心重新获取",
                            error_class="AuthFailed",
                            elapsed_ms=int((_t.monotonic() - started) * 1000),
                        )
                    if r.status_code == 403:
                        body_preview = (r.text or "").strip().lower()
                        is_waf = "<html" in body_preview or "cloudflare" in body_preview or "just a moment" in body_preview
                        return ProviderResult(
                            error=(
                                "聚影触发站点防爬盾/IP 风控拦截（HTTP 403），请在「设置 → 出站代理」配置代理或过盾服务后重试"
                                if is_waf
                                else "聚影个人 API Key 已被风控或无权限（HTTP 403），请前往 jying.top 检查 Key 状态"
                            ),
                            error_class="RateLimited" if is_waf else "AuthFailed",
                            elapsed_ms=int((_t.monotonic() - started) * 1000),
                        )
                    if r.status_code in (204, 304, 404):
                        return ProviderResult(items=[], elapsed_ms=int((_t.monotonic() - started) * 1000), status_code=r.status_code)
                    r.raise_for_status()
                    movies = boost_juying_tmdb_matches(_checked_search_list(r.json(), "results", "movies"), cfg.get("_tmdb_id"))
                    _juying_fetch_detail_items(
                        movies[:detail_limit], url_tpl=f"{server}/api/read/v1/movie/{{mid}}/resources/",
                        headers=headers, proxies=proxies, cfg=cfg, append_fn=_append_res,
                    )
                finally:
                    _JUYING_PERSONAL_KEY_LOCK.release()
            elapsed = int((_t.monotonic() - started) * 1000)
            return ProviderResult(items=items, elapsed_ms=elapsed)
        except CancelledError:
            raise
        except OutboundBusyError:
            elapsed = int((_t.monotonic() - started) * 1000)
            if items:
                return ProviderResult(items=items, elapsed_ms=elapsed)
            return ProviderResult(error="本轮搜索总耗时已到上限，已跳过该源", error_class="Busy", elapsed_ms=elapsed)
        except Exception as exc:
            elapsed = int((_t.monotonic() - started) * 1000)
            if items:
                return ProviderResult(items=items, elapsed_ms=elapsed)
            sc, ra = _extract_http_error_meta(exc)
            err_msg, err_cls, dbg = _sanitize_provider_error(self.display_name, exc, key=self.key)
            return ProviderResult(
                error=err_msg, error_class=err_cls, detail_debug=dbg, elapsed_ms=elapsed,
                status_code=sc, retry_after_seconds=ra,
            )


DEFAULT_RE0_SERVER = "https://re0.me"


def resolve_juying_proxies(server: str, *, override_cfg: dict[str, Any] | None = None) -> dict[str, str] | None:
    try:
        return build_proxies("juying", target_url=server, override_cfg=override_cfg) or build_proxies(
            "subreq", target_url=server, override_cfg=override_cfg
        )
    except Exception as exc:
        logger.debug("juying resolve outbound proxy skipped: %s", exc)
        return None


_resolve_juying_proxies = resolve_juying_proxies


def _resolve_re0_proxies(server: str, *, override_cfg: dict[str, Any] | None = None) -> dict[str, str] | None:
    try:
        return build_proxies("re0", target_url=server, override_cfg=override_cfg) or build_proxies(
            "subreq", target_url=server, override_cfg=override_cfg
        )
    except Exception as exc:
        logger.debug("re0 resolve outbound proxy skipped: %s", exc)
        return None


def _checked_search_list(data: Any, *keys: str) -> list[Any]:
    """搜索源专用列表校验：保留缺键/坏类型报错，但容忍上游 0 结果时把已知列表键序列化为 null。"""
    check_envelope(data)
    for key in keys:
        if isinstance(data.get(key), list):
            return checked_list(data, key)
    if any(key in data and data.get(key) is None for key in keys):
        total = data.get("total", data.get("count"))
        if total in (None, 0):
            return []
    return checked_list(data, *keys)


def _re0_rows(response):
    if response.status_code in (204, 304, 404):
        return []
    body = response.json()
    check_envelope(body)
    if isinstance(body.get("data"), dict):
        return _checked_search_list(body["data"], "items", "resources", "results")
    return _checked_search_list(body, "data", "resources", "results")


def _re0_check_resp_error(r: Any, *, started: float, is_cookie: bool) -> ProviderResult | None:
    elapsed = int((time.monotonic() - started) * 1000)
    if is_cloudflare_challenge_response(r):
        msg = (
            "RE0 (re0.me) 触发 Cloudflare 安全验证或 cf_clearance 已过期，请配置海外出站代理并更新浏览器 Cookie"
            if is_cookie
            else "RE0 (re0.me) 触发 Cloudflare 安全验证或地区 IP 限制，请检查出站代理或使用开放网关"
        )
        return ProviderResult(error=msg, error_class="CloudflareChallenge", elapsed_ms=elapsed)
    if r.status_code == 429:
        ra = _extract_retry_after_from_response(r) or 60.0
        return ProviderResult(error="RE0 接口触发频率限制（HTTP 429），已自动暂停本次检索", error_class="RateLimited", elapsed_ms=elapsed, status_code=429, retry_after_seconds=ra)
    if r.status_code in (401, 403):
        msg = "RE0 浏览器 Cookie 已失效或无权访问，请重新复制 Cookie" if is_cookie else "RE0 OpenAPI Key 无效或无权限"
        return ProviderResult(error=msg, error_class="AuthFailed", elapsed_ms=elapsed)
    return None


def _re0_search_openapi(
    *,
    server: str,
    cred: str,
    keyword: str,
    deep: int,
    cfg: dict[str, Any],
    base_headers: dict[str, str],
    proxies: dict[str, str] | None,
    display_name: str,
    started: float,
) -> ProviderResult:
    headers = {**base_headers, "Accept": "application/json", "X-API-Key": cred, "Authorization": f"Bearer {cred}"}
    req_params, used_tmdb = build_re0_openapi_params(keyword, deep, cfg)
    r = safe_fetch(
        f"{server}/api/open/search", params=req_params, headers=headers, proxies=proxies,
        timeout=_clamped_timeout(EXTERNAL_TIMEOUT, cfg), check_active=lambda: _check_budget(cfg),
    )
    err = _re0_check_resp_error(r, started=started, is_cookie=False)
    if err is not None:
        return err
    if r.status_code in (204, 304, 404):
        return ProviderResult(items=[], elapsed_ms=int((time.monotonic() - started) * 1000), status_code=r.status_code)
    r.raise_for_status()
    raw_list = _re0_rows(r)
    if not raw_list and used_tmdb:
        try:
            if _throttle_authenticated_site("re0", cfg=cfg)[0]:
                fb_params = {k: v for k, v in req_params.items() if k not in ("tmdb_id", "media_type")}
                r2 = safe_fetch(
                    f"{server}/api/open/search", params=fb_params, headers=headers, proxies=proxies,
                    timeout=_clamped_timeout(EXTERNAL_TIMEOUT, cfg), check_active=lambda: _check_budget(cfg),
                )
                err2 = _re0_check_resp_error(r2, started=started, is_cookie=False)
                if err2 is not None:
                    return err2
                if r2.status_code not in (204, 304, 404):
                    r2.raise_for_status()
                    raw_list = _re0_rows(r2)
        except CancelledError:
            raise
        except OutboundBusyError:
            raw_list = []
    items: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for entry in raw_list if isinstance(raw_list, list) else []:
        if not isinstance(entry, dict):
            continue
        it = _juying_resource_to_item(
            {
                "share_link": entry.get("url") or entry.get("share_link") or entry.get("share_url") or "",
                "extraction_code": entry.get("unlock_code") or entry.get("access_code") or entry.get("pwd") or "",
                "movie_title": entry.get("title") or entry.get("name") or keyword,
                "resource_type": entry.get("pan_type") or entry.get("drive_type") or entry.get("resource_type") or "",
                "description": entry.get("remark") or entry.get("description") or "",
                "file_size": entry.get("share_size") or entry.get("file_size") or "",
                "provider": "re0",
            },
            movie_title=str(entry.get("title") or keyword),
            source_label=display_name,
        )
        if it and it["shareurl"] not in seen_urls:
            seen_urls.add(it["shareurl"])
            it["source_key"] = "re0"
            items.append(it)
    return ProviderResult(items=items, elapsed_ms=int((time.monotonic() - started) * 1000))


def _re0_search_cookie(
    *,
    server: str,
    cred: str,
    keyword: str,
    deep: int,
    cfg: dict[str, Any],
    base_headers: dict[str, str],
    proxies: dict[str, str] | None,
    display_name: str,
    started: float,
) -> ProviderResult:
    headers = {**base_headers, "Cookie": cred, "Referer": f"{server}/"}
    r = safe_fetch(
        f"{server}/search",
        params={"tab": "media", "query": keyword, "page": 1, "type": "multi"},
        headers=headers, proxies=proxies,
        timeout=_clamped_timeout(EXTERNAL_TIMEOUT, cfg), check_active=lambda: _check_budget(cfg),
    )
    err = _re0_check_resp_error(r, started=started, is_cookie=True)
    if err is not None:
        return err
    if r.status_code in (204, 304, 404):
        return ProviderResult(items=[], elapsed_ms=int((time.monotonic() - started) * 1000), status_code=r.status_code)
    r.raise_for_status()
    html_search = r.text or ""
    items: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for it in _extract_re0_links_from_html(html_search, page_title=keyword, source_label=display_name):
        if it["shareurl"] not in seen_urls:
            seen_urls.add(it["shareurl"])
            items.append(it)

    detail_paths: list[str] = []
    for m in _RE0_MEDIA_HREF_RE.finditer(html_search):
        p = m.group(1)
        if p not in detail_paths:
            detail_paths.append(p)
    detail_paths = prioritize_re0_detail_paths(html_search, detail_paths, tmdb_id=cfg.get("_tmdb_id"), keyword=keyword)
    for dp in detail_paths[: (4 if deep else 2)]:
        try:
            ok_sub, _ = _throttle_authenticated_site("re0", cfg=cfg)
            if not ok_sub:
                break
            dr = safe_fetch(
                f"{server}{dp}", headers=headers, proxies=proxies,
                timeout=_clamped_timeout((8.0, 12.0), cfg, max_read=12.0), check_active=lambda: _check_budget(cfg),
            )
            if is_cloudflare_challenge_response(dr) or dr.status_code in (401, 403, 429):
                logger.warning("re0 detail hit status=%s/cf, aborting fan-out", getattr(dr, "status_code", 0))
                break
            if dr.status_code != 200:
                continue
            dhtml = dr.text or ""
            title_m = re.search(r"<title[^>]*>(.*?)</title>", dhtml, re.IGNORECASE | re.DOTALL)
            ptitle = re.sub(r"\s*[-|–]\s*RE0.*$", "", title_m.group(1).strip(), flags=re.IGNORECASE) if title_m else keyword
            for it in _extract_re0_links_from_html(dhtml, page_title=ptitle or keyword, source_label=display_name):
                if it["shareurl"] not in seen_urls:
                    seen_urls.add(it["shareurl"])
                    items.append(it)
        except CancelledError:
            raise
        except OutboundBusyError as busy_exc:
            logger.debug("re0 detail budget reached path=%s err=%s", dp, busy_exc)
            break
        except Exception as sub_exc:
            logger.debug("re0 detail skipped path=%s err=%s", dp, type(sub_exc).__name__)
            break
    return ProviderResult(items=items, elapsed_ms=int((time.monotonic() - started) * 1000))


class Re0Provider(SearchProvider):
    """v2.36.3: RE0 / 影巢（https://re0.me/）多网盘资源搜索源。

    - 支持浏览器 `Cookie` 检索（`/search?tab=media&query=...` + 详情页提取公开/免积分网盘链接，自动复用出站代理）；
    - 也支持官方 OpenAPI / 兼容代理网关（`X-API-Key` / `Bearer`）；
    - 若遇 Cloudflare Turnstile 安全验证或大陆 IP 限制，绝不绕过，立即返回明确中文提示。
    """

    key = "re0"
    display_name = "RE0 / 影巢 (re0.me)"
    default_enabled = False
    config_fields = ("server", "username")
    secret_fields = ("token",)
    public_fields = ("server", "username")
    default_drive_scopes = ("115", "magnet")

    def search(
        self,
        keyword: str,
        deep: int,
        *,
        drive_type: str | None = None,
        drive_types: list[str] | None = None,
        config: dict[str, Any] | None = None,
    ) -> ProviderResult:
        import time as _t

        started = _t.monotonic()
        scopes = _effective_provider_scopes(self, config)
        if not _provider_drive_allowed(drive_type, drive_types, scopes):
            return ProviderResult(items=[], elapsed_ms=0)
        cfg = config or {}
        raw_server = str(cfg.get("server") or DEFAULT_RE0_SERVER).strip().rstrip("/") or DEFAULT_RE0_SERVER
        try:
            proxies = _resolve_re0_proxies(raw_server, override_cfg=cfg.get("_outbound_proxy_cfg"))
            server = net_safety.validate_outbound_url(raw_server, resolve_dns=needs_local_dns(raw_server, proxies)).rstrip("/")
        except ValueError as exc:
            return ProviderResult(error=f"RE0 站点地址不合法：{exc}", error_class="InvalidConfig", elapsed_ms=0)
        cred = str(cfg.get("token") or "").strip()
        if not cred:
            return ProviderResult(
                error="未配置 RE0 (re0.me) Cookie 或 OpenAPI Key（请在「设置 → 资源搜索 → RE0」配置）",
                error_class="InvalidConfig",
                elapsed_ms=0,
            )

        base_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        try:
            ok_quota, quota_err = _throttle_authenticated_site("re0", cfg=cfg)
            if not ok_quota:
                return ProviderResult(
                    error=quota_err,
                    error_class="LocalQuotaPaused",
                    elapsed_ms=int((_t.monotonic() - started) * 1000),
                )
            if not looks_like_cookie_header(cred):
                return _re0_search_openapi(
                    server=server, cred=cred, keyword=keyword, deep=deep, cfg=cfg,
                    base_headers=base_headers, proxies=proxies, display_name=self.display_name, started=started,
                )
            return _re0_search_cookie(
                server=server, cred=cred, keyword=keyword, deep=deep, cfg=cfg,
                base_headers=base_headers, proxies=proxies, display_name=self.display_name, started=started,
            )
        except CancelledError:
            raise
        except OutboundBusyError:
            return ProviderResult(error="本轮搜索总耗时已到上限，已跳过该源", error_class="Busy", elapsed_ms=int((_t.monotonic() - started) * 1000))
        except Exception as exc:
            elapsed = int((_t.monotonic() - started) * 1000)
            sc, ra = _extract_http_error_meta(exc)
            err_msg, err_cls, dbg = _sanitize_provider_error(self.display_name, exc, key=self.key)
            return ProviderResult(
                error=err_msg, error_class=err_cls, detail_debug=dbg, elapsed_ms=elapsed,
                status_code=sc, retry_after_seconds=ra,
            )


class TelegramUserSearchProvider(SearchProvider):
    """v2.48.0: 使用已绑定的 Telegram 个人账号（MTProto）在已关注频道/对话中检索网盘与磁力资源。"""

    key = "tg_user"
    display_name = "Telegram 频道（已绑定账号）"
    default_enabled = False
    config_fields = ("server",)
    public_fields = ("server",)

    def search(
        self,
        keyword: str,
        deep: int,
        *,
        drive_type: str | None = None,
        drive_types: list[str] | None = None,
        config: dict[str, Any] | None = None,
    ) -> ProviderResult:
        started = time.monotonic()
        cfg = config or {}
        raw_scope = str(cfg.get("server") or "monitored").strip().lower()
        scope = "all" if raw_scope == "all" else "monitored"
        try:
            _check_budget(cfg)
            from app.services.telegram_user_monitor import search_user_messages

            dl = cfg.get("_deadline")
            rem_timeout = min(22.0, max(0.0, float(dl) - time.monotonic())) if dl is not None else 22.0
            if rem_timeout <= 0.0:
                return ProviderResult(error="本轮搜索总耗时已到上限，已跳过该源", error_class="Busy", elapsed_ms=0)
            res = search_user_messages(
                None,
                keyword=keyword,
                limit=40 if deep else 25,
                scope=scope,
                timeout=rem_timeout,
                cancel_event=cfg.get("_cancel_event"),
            )
            elapsed = int((time.monotonic() - started) * 1000)
            if not isinstance(res, dict) or not res.get("ok"):
                err_msg = str((res or {}).get("error") or "Telegram 频道搜索失败")
                if (res or {}).get("error_class") == "Busy":
                    return ProviderResult(error=err_msg, error_class="Busy", elapsed_ms=elapsed)
                flood_s = (res or {}).get("flood_wait_seconds")
                if flood_s is not None:
                    return ProviderResult(
                        error=err_msg,
                        error_class="RateLimited",
                        elapsed_ms=elapsed,
                        retry_after_seconds=float(flood_s),
                    )
                if "会话已失效" in err_msg or "重新登录" in err_msg:
                    return ProviderResult(error=err_msg, error_class="AuthFailed", elapsed_ms=elapsed)
                if "未绑定" in err_msg or "尚未勾选" in err_msg or "未安装" in err_msg:
                    return ProviderResult(error=err_msg, error_class="InvalidConfig", elapsed_ms=elapsed)
                return ProviderResult(error=err_msg, error_class="TelegramSearchError", elapsed_ms=elapsed)

            wanted: set[str] | None = None
            if drive_type:
                norm = _normalize_drive_type(drive_type)
                if norm:
                    wanted = {norm}
            elif drive_types:
                wanted = {n for n in (_normalize_drive_type(x) for x in drive_types) if n}

            items_out: list[dict[str, Any]] = []
            for item in list(res.get("items") or []):
                if not isinstance(item, dict):
                    continue
                dt = _normalize_drive_type(item.get("drive_type"))
                if wanted and dt and dt not in wanted:
                    continue
                items_out.append(item)
            return ProviderResult(items=items_out, elapsed_ms=elapsed)
        except CancelledError:
            raise
        except OutboundBusyError:
            return ProviderResult(error="本轮搜索总耗时已到上限，已跳过该源", error_class="Busy", elapsed_ms=int((time.monotonic() - started) * 1000))
        except Exception as exc:
            elapsed = int((time.monotonic() - started) * 1000)
            err_msg, err_cls, dbg = _sanitize_provider_error(self.display_name, exc, key=self.key)
            return ProviderResult(error=err_msg, error_class=err_cls, detail_debug=dbg, elapsed_ms=elapsed)


_PROVIDERS: dict[str, SearchProvider] = {}


def register_provider(provider: SearchProvider) -> None:
    key = str(provider.key or "").strip()
    if not key:
        raise ValueError("SearchProvider.key 不能为空")
    _PROVIDERS[key] = provider


def get_provider(key: str) -> SearchProvider | None:
    return _PROVIDERS.get(str(key or "").strip())


def iter_providers() -> list[SearchProvider]:
    return list(_PROVIDERS.values())


def provider_keys() -> tuple[str, ...]:
    return tuple(_PROVIDERS.keys())


register_provider(NetSearchProvider())
register_provider(TgWebProvider())
register_provider(MikanProvider())
register_provider(CloudSaverProvider())
register_provider(PanSouProvider())
register_provider(JuyingProvider())
register_provider(Re0Provider())
register_provider(TorznabProvider())
register_provider(MagnetRssProvider())
register_provider(TelegramUserSearchProvider())
