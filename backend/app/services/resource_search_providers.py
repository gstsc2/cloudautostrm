from __future__ import annotations

import abc
import base64
from collections import deque
import json
import logging
import os
import random
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import requests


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


def _throttle_authenticated_site(site_key: str) -> tuple[bool, str]:
    """对带登录态/配额的第三方站点施加进程级最小请求间隔与 1 小时滑动窗口软配额。"""
    key = str(site_key or "").strip().lower()
    cfg = _AUTHENTICATED_SITE_LIMITS.get(key)
    if cfg is None:
        return True, ""
    min_iv, max_iv, default_hourly_cap = cfg
    try:
        hourly_cap = int(os.getenv(f"RESOURCE_SEARCH_{key.upper()}_HOURLY_LIMIT", str(default_hourly_cap)) or default_hourly_cap)
    except ValueError:
        hourly_cap = default_hourly_cap
    hourly_cap = max(1, hourly_cap)

    skip_sleep = (os.getenv("XXM_TESTING") == "1") and (not _SITE_PACING_FORCE_IN_TEST)
    wait_s = 0.0
    with _SITE_RATE_LOCK:
        now = time.monotonic()
        hits = _SITE_HOURLY_HITS.setdefault(key, deque())
        cutoff = now - 3600.0
        while hits and hits[0] < cutoff:
            hits.popleft()
        if len(hits) >= hourly_cap:
            return False, f"站点 {key} 请求已达本小时安全配额上限（{hourly_cap} 次/小时），已自动暂停以防掉 Cookie 或风控"
        last_at = _SITE_LAST_REQUEST_AT.get(key, 0.0)
        if not skip_sleep and last_at > 0:
            interval = random.uniform(min_iv, max_iv)
            elapsed = now - last_at
            if elapsed < interval:
                wait_s = interval - elapsed
        # 先预占位，避免多线程同时通过检查后齐发请求
        scheduled_at = now + wait_s
        _SITE_LAST_REQUEST_AT[key] = scheduled_at
        hits.append(scheduled_at)

    if wait_s > 0:
        time.sleep(wait_s)
    return True, ""


SUPPORTED_CLOUD_TYPES = {
    "quark",
    "pan123",
    "123",
    "pan115",
    "cloud115",
    "115",
    "uc",
    "tianyi",
    "cloud189",
    "aliyun",
    "xunlei",
    "baidupan",
    "baidu",
    "yidong",
    "mobile",
    "guangya",
}


def _normalize_drive_type(value: str | None) -> str | None:
    v = str(value or "").strip()
    if not v:
        return None
    k = v.lower()
    mapping = {
        "pan115": "115",
        "cloud115": "115",
        "115": "115",
        "pan123": "123pan",
        "123pan": "123pan",
        "123": "123pan",
        "tianyi": "cloud189",
        "cloud189": "cloud189",
        "yidong": "cloud139",
        "mobile": "cloud139",
        "cloud139": "cloud139",
        "baidupan": "baidu",
        "baidu": "baidu",
        "quark": "quark",
        "uc": "uc",
        "aliyun": "aliyun",
        "alipan": "aliyun",
        "ali": "aliyun",
        "xunlei": "xunlei",
        "guangya": "guangya",
        "magnet": "magnet",
    }
    return mapping.get(k) or k


_KNOWN_DRIVE_TYPES = {
    "quark",
    "115",
    "123pan",
    "cloud189",
    "cloud139",
    "baidu",
    "uc",
    "aliyun",
    "xunlei",
    "guangya",
    "magnet",
}

_URL_OR_PWD_RE = re.compile(r"https?://\S+|[?&]pwd=[^&\s\"'\]}]+", re.I)


def extract_net_search_items(data: Any) -> list[dict[str, Any]] | None:
    """R2-61: 兼容内置聚合（net）三种真实返回形状。

    1. 顶层裸 JSON 数组：`[{taskname, shareurl, type, verify}, ...]`；
    2. 顶层 dict 且 `data`/`items`/`result`/`list` 为数组；
    3. 顶层 dict 含嵌套包装（如 `{"code": 0, "data": {"items": [...]}}`）。
    仅当既不是 list 也不含任何列表字段时返回 None。
    """
    raw_list: list[Any] | None = None
    if isinstance(data, list):
        raw_list = data
    elif isinstance(data, dict):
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
    from app.core.net_safety import humanize_adapter_error

    rid = _uuid.uuid4().hex[:8]
    err_cls = error_class or (type(exc_or_msg).__name__ if isinstance(exc_or_msg, BaseException) else "SearchProviderError")
    raw_detail = (raw_snippet or str(exc_or_msg or "")).strip().replace("\r", " ").replace("\n", " ")[:400]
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
    "tianyi": ("tianyi", "cloud189"),
    "115": ("115", "pan115", "cloud115"),
    "123": ("123", "pan123", "123pan"),
    "baidu": ("baidu", "baiduPan", "baidupan"),
    "mobile": ("mobile", "cloud139"),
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
DEFAULT_PANSOU_CLOUD_TYPES = ("quark", "123", "115", "uc", "tianyi", "aliyun", "xunlei", "baidu", "mobile")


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
    from datetime import datetime

    try:
        dt = datetime.fromisoformat(str(iso_time_str))
        dt_cst = dt if dt > datetime.now() else dt
        return dt_cst.strftime("%Y-%m-%d %H:%M:%S") if dt_cst.year >= 1970 else ""
    except Exception as exc:
        logger.debug("format datetime failed: %s", exc)
        return ""


CLOUDSAVER_TIMEOUT = (3.05, 25.0)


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


class CloudSaverClient:
    def __init__(self, server: str):
        self.server = server.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({"Content-Type": "application/json"})

    def set_auth(self, username: str, password: str, token: str = "") -> None:
        self.username = username
        self.password = password
        self.token = token
        if token:
            self.session.headers.update({"Authorization": f"Bearer {token}"})
        else:
            self.session.headers.pop("Authorization", None)

    def login(self) -> dict[str, Any]:
        url = f"{self.server}/api/user/login"
        _log_debug("[cloudsaver.login] request", {"url": url, "username": self.username})
        res = self.session.post(url, json={"username": self.username, "password": self.password}, timeout=_get_cloudsaver_timeout())
        data = res.json()
        _log_debug("[cloudsaver.login] response", {"status_code": res.status_code, "json": data})
        if data.get("success"):
            token = ((data.get("data") or {}).get("token")) or ""
            self.token = token
            self.session.headers.update({"Authorization": f"Bearer {token}"})
            return {"success": True, "token": token}
        return {"success": False, "message": data.get("message") or "CloudSaver 登录失败"}

    def search(self, keyword: str, last_message_id: str = "") -> dict[str, Any]:
        url = f"{self.server}/api/search"
        _log_debug("[cloudsaver.search] request", {"url": url, "keyword": keyword, "lastMessageId": last_message_id})
        res = self.session.get(
            url,
            params={"keyword": keyword, "lastMessageId": last_message_id},
            timeout=_get_cloudsaver_timeout(),
        )
        data = res.json()
        _log_debug("[cloudsaver.search] response", {"status_code": res.status_code, "json": data})
        if data.get("success"):
            return {"success": True, "data": data.get("data") or []}
        return {"success": False, "message": data.get("message") or "CloudSaver 搜索失败"}

    def auto_login_search(self, keyword: str) -> dict[str, Any]:
        if not getattr(self, "token", None):
            r = self.login()
            if not r.get("success"):
                return r
            token = r.get("token") or ""
            search = self.search(keyword)
            if search.get("success"):
                search["new_token"] = token
            return search

        search = self.search(keyword)
        if search.get("success"):
            return search
        r = self.login()
        if not r.get("success"):
            return search
        token = r.get("token") or ""
        search = self.search(keyword)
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
                tm = item.get("datetime") or item.get("time") or ""
                if tm:
                    tm = _iso_to_cst(str(tm))
                cloud_links = item.get("cloudLinks") or item.get("cloud_links") or []
                if not isinstance(cloud_links, list):
                    continue
                for cl in cloud_links:
                    if not isinstance(cl, dict):
                        continue
                    url = str(cl.get("url") or cl.get("link") or "").strip()
                    if not url or url in link_set:
                        continue
                    drive = str(cl.get("cloudType") or cl.get("type") or "").lower()
                    if drive and drive not in SUPPORTED_CLOUD_TYPES:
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
    def __init__(self, server: str):
        self.server = server.rstrip("/")
        self.session = requests.Session()

    def search(
        self,
        keyword: str,
        refresh: bool = False,
        *,
        drive_type: str | None = None,
        drive_types: list[str] | None = None,
        raise_on_error: bool = False,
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
            res = self.session.get(url, params=params, timeout=EXTERNAL_TIMEOUT)
            if raise_on_error:
                res.raise_for_status()
            data = res.json()
            if data.get("code") != 0:
                if raise_on_error:
                    msg = str(data.get("message") or data.get("msg") or f"code={data.get('code')}")
                    raise RuntimeError(f"PanSou 返回异常: {msg}")
                return []
            merged = (data.get("data") or {}).get("merged_by_type") or {}
            if not isinstance(merged, dict):
                return []
            items: list[Any] = []
            # 按请求的每个类型汇总结果，避免只取单一类型遗漏其他可用网盘
            for ct in cloud_types:
                for k in _pansou_merged_keys(ct):
                    if isinstance(merged.get(k), list):
                        items.extend(merged.get(k) or [])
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
        for item in search_results:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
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
            out.append(
                {
                    "shareurl": url,
                    "taskname": title,
                    "content": content,
                    "datetime": tm,
                    "channel": str(item.get("source") or ""),
                    "source": "PanSou",
                }
            )
        return out


@dataclass
class ProviderResult:
    items: list[dict[str, Any]] = field(default_factory=list)
    new_token: str | None = None
    error: str | None = None
    error_class: str | None = None
    detail_debug: str | None = None
    elapsed_ms: int | None = None
    status_code: int | None = None
    retry_after_seconds: float | None = None


class SearchProvider(abc.ABC):
    """资源搜索源插件基类。

    新增搜索源时实现本类并调用 register_provider 注册，
    无需修改 fetch_task_suggestions 主流程。
    """

    key: str = ""
    display_name: str = ""
    default_enabled: bool = False
    # 允许通过 update_source 写入的配置字段（明文字段）
    config_fields: tuple[str, ...] = ()
    # 仅在非空时写入且不通过 list_sources 回显的敏感字段
    secret_fields: tuple[str, ...] = ()
    # list_sources 对外回显的配置字段
    public_fields: tuple[str, ...] = ()
    # 默认适用网盘/能力范围（空元组表示全部网盘均生效；如 ("115", "magnet") 表示仅在涉及 115 或离线磁力时调用）
    default_drive_scopes: tuple[str, ...] = ()

    @abc.abstractmethod
    def search(
        self,
        keyword: str,
        deep: int,
        *,
        drive_type: str | None = None,
        drive_types: list[str] | None = None,
        config: dict[str, Any] | None = None,
    ) -> ProviderResult:
        """执行搜索。

        drive_type：单一强制网盘类型（已指定账号或已知分享链接类型）。
        drive_types：候选网盘类型集合（通常为当前可用网盘账号类型）。
        不支持按类型检索的源可忽略这两个参数，结果会在汇总层统一过滤。
        """
        ...


class NetSearchProvider(SearchProvider):
    key = "net"
    display_name = "内置聚合"
    # R2-39: 外部聚合站点不稳定且可配置，默认关闭避免无感返回 0 条误导用户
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
        import time as _t

        started = _t.monotonic()
        try:
            cfg = config or {}
            custom_server = str(cfg.get("server") or "").strip().rstrip("/")
            base_url = custom_server or base64.b64decode("aHR0cHM6Ly9wYW5zZWFyY2guMTIzY2YudG9w").decode()
            url = f"{base_url}/task_suggestions"
            r = requests.get(url, params={"q": keyword.lower(), "d": str(deep)}, timeout=EXTERNAL_TIMEOUT)
            r.raise_for_status()
            try:
                data = r.json()
            except Exception as exc:
                elapsed = int((_t.monotonic() - started) * 1000)
                err_msg, err_cls, dbg = _sanitize_provider_error(
                    self.display_name,
                    f"{self.display_name}响应格式异常（非 JSON）",
                    key=self.key,
                    raw_snippet=(r.text or "")[:300] or str(exc),
                    error_class="InvalidJsonResponse",
                )
                return ProviderResult(
                    error=err_msg,
                    error_class=err_cls,
                    detail_debug=dbg,
                    elapsed_ms=elapsed,
                )
            elapsed = int((_t.monotonic() - started) * 1000)
            items = extract_net_search_items(data)
            if items is not None:
                return ProviderResult(items=items, elapsed_ms=elapsed)
            err_msg, err_cls, dbg = _sanitize_provider_error(
                self.display_name,
                f"{self.display_name}响应格式异常",
                key=self.key,
                raw_snippet=(r.text or "")[:300] or type(data).__name__,
                error_class="InvalidResponseSchema",
            )
            return ProviderResult(
                error=err_msg,
                error_class=err_cls,
                detail_debug=dbg,
                elapsed_ms=elapsed,
            )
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
        from app.core.net_safety import humanize_adapter_error

        started = _t.monotonic()
        try:
            cfg = config or {}
            server = str(cfg.get("server") or "").strip()
            username = str(cfg.get("username") or "").strip()
            password = str(cfg.get("password") or "")
            token = str(cfg.get("token") or "")
            if not (server and username and password):
                return ProviderResult(error="未配置服务地址或账号密码", elapsed_ms=0)
            cs = CloudSaverClient(server)
            cs.set_auth(username=username, password=password, token=token)
            search = cs.auto_login_search(keyword.lower())
            elapsed = int((_t.monotonic() - started) * 1000)
            if not search.get("success"):
                raw_err = str(search.get("message") or search.get("error") or "认证失败或服务不可用")
                err_msg, err_cls, dbg = _sanitize_provider_error(self.display_name, raw_err, key=self.key, raw_snippet=raw_err)
                return ProviderResult(error=err_msg, error_class=err_cls, detail_debug=dbg, elapsed_ms=elapsed)
            new_token = str(search.get("new_token") or "") or None
            _log_debug("[cloudsaver.search] raw_data", search.get("data"))
            results = cs.clean_search_results(search.get("data"), keyword=keyword.lower())
            _log_debug("[cloudsaver.search] cleaned_results", {"count": len(results), "items": results[:20]})
            return ProviderResult(items=results, new_token=new_token, elapsed_ms=elapsed)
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
        from app.core.net_safety import humanize_adapter_error

        started = _t.monotonic()
        try:
            cfg = config or {}
            server = str(cfg.get("server") or "").strip()
            if not server:
                return ProviderResult(error="未配置 PanSou 服务地址", elapsed_ms=0)
            ps = PanSouClient(server)
            items = ps.search(
                keyword.lower(),
                refresh=deep == 1,
                drive_type=drive_type,
                drive_types=drive_types,
                raise_on_error=True,
            )
            elapsed = int((_t.monotonic() - started) * 1000)
            return ProviderResult(items=items, elapsed_ms=elapsed)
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


_MAGNET_LINK_RE = re.compile(r"magnet:\?xt=urn:btih:[a-zA-Z0-9]{32,40}[^\s\"'<>]*", re.IGNORECASE)
_BTIH_HEX_RE = re.compile(r"\b([a-fA-F0-9]{40})\b")

MAGNET_RSS_PRESETS: list[dict[str, str]] = [
    {
        "id": "dmhy",
        "name": "动漫花园（DMHY 关键词 RSS）",
        "url": "https://share.dmhy.org/topics/rss/rss.xml?keyword={q}",
        "kind": "magnet_rss",
        "note": "适合日番/国漫新番磁力搜索与自动追更",
    },
    {
        "id": "nyaa",
        "name": "Nyaa（动漫/日剧磁力 RSS）",
        "url": "https://nyaa.si/?page=rss&q={q}&c=0_0&f=0",
        "kind": "magnet_rss",
        "note": "国际开源 BT 磁力源，需容器可访问外网或配置出站代理",
    },
    {
        "id": "acgnx",
        "name": "末日动漫（AcgnX 磁力 RSS）",
        "url": "https://share.acgnx.se/rss.xml?keyword={q}",
        "kind": "magnet_rss",
        "note": "中文动画/字幕组磁力源",
    },
    {
        "id": "prowlarr",
        "name": "Prowlarr / Jackett Torznab 聚合",
        "url": "http://127.0.0.1:9696/1/api",
        "kind": "torznab",
        "note": "对接自建 Prowlarr 或 Jackett，一协议通吃百余 BT/PT 磁力索引站",
    },
]


def _format_bytes_human(size_bytes: int | None) -> str:
    if not size_bytes or size_bytes <= 0:
        return ""
    val = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.2f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return ""


def _parse_xml_magnet_items(xml_text: str, *, source_label: str, keyword: str = "", filter_by_keyword: bool = False) -> list[dict[str, Any]]:
    """通用解析 Torznab / RSS 2.0 / Atom XML，提取磁力链接、体积、做种数与发布时间。"""
    import xml.etree.ElementTree as ET
    from urllib.parse import quote

    root = ET.fromstring(xml_text)
    entries = list(root.findall(".//item"))
    if not entries:
        entries = list(root.findall(".//{http://www.w3.org/2005/Atom}entry"))

    kw_tokens = [tok.strip().lower() for tok in re.split(r"\s+", str(keyword or "").strip()) if tok.strip()]
    out: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for node in entries:
        title = ""
        link = ""
        pub_date = ""
        size_bytes = 0
        seeders = ""
        magnet_url = ""
        info_hash = ""
        desc_text = ""

        for child in list(node):
            tag = str(child.tag or "").split("}")[-1].lower()
            text_val = str(child.text or "").strip()
            if tag == "title" and text_val:
                title = text_val
            elif tag == "link":
                href = str(child.attrib.get("href") or "").strip()
                cand = href or text_val
                if cand.lower().startswith("magnet:?"):
                    magnet_url = cand
                elif cand and not link:
                    link = cand
            elif tag in ("pubdate", "published", "updated") and text_val:
                pub_date = text_val
            elif tag == "size" and text_val.isdigit():
                size_bytes = int(text_val)
            elif tag == "enclosure":
                enc_url = str(child.attrib.get("url") or "").strip()
                enc_len = str(child.attrib.get("length") or "").strip()
                if enc_url.lower().startswith("magnet:?"):
                    magnet_url = enc_url
                if enc_len.isdigit() and size_bytes <= 0:
                    size_bytes = int(enc_len)
            elif tag == "attr":
                attr_name = str(child.attrib.get("name") or "").strip().lower()
                attr_val = str(child.attrib.get("value") or "").strip()
                if attr_name == "magneturl" and attr_val.lower().startswith("magnet:?"):
                    magnet_url = attr_val
                elif attr_name == "infohash" and attr_val:
                    info_hash = attr_val
                elif attr_name == "size" and attr_val.isdigit() and size_bytes <= 0:
                    size_bytes = int(attr_val)
                elif attr_name == "seeders" and attr_val:
                    seeders = attr_val
            elif tag in ("description", "summary", "guid") and text_val:
                if not magnet_url:
                    m = _MAGNET_LINK_RE.search(text_val)
                    if m:
                        magnet_url = m.group(0)
                if tag in ("description", "summary") and not desc_text:
                    desc_text = text_val[:200]

        if not magnet_url and link.lower().startswith("magnet:?"):
            magnet_url = link
        if not magnet_url and info_hash:
            dn = quote(title or info_hash, safe="")
            magnet_url = f"magnet:?xt=urn:btih:{info_hash}&dn={dn}"
        if not magnet_url:
            m_hash = _BTIH_HEX_RE.search(f"{link} {desc_text}")
            if m_hash:
                ih = m_hash.group(1)
                magnet_url = f"magnet:?xt=urn:btih:{ih}&dn={quote(title or ih, safe='')}"

        if not magnet_url:
            continue
        if filter_by_keyword and kw_tokens:
            hay = f"{title} {desc_text}".lower()
            if not all(tok in hay for tok in kw_tokens):
                continue

        canon_key = magnet_url.split("&")[0].lower()
        if canon_key in seen_urls:
            continue
        seen_urls.add(canon_key)

        meta_parts: list[str] = []
        if size_bytes > 0:
            meta_parts.append(f"体积 {_format_bytes_human(size_bytes)}")
        if seeders:
            meta_parts.append(f"做种 {seeders}")
        meta_parts.append("115 离线磁力")

        out.append(
            {
                "taskname": title or "磁力资源",
                "shareurl": magnet_url,
                "content": " · ".join(meta_parts),
                "datetime": _iso_to_cst(pub_date) or pub_date or None,
                "channel": source_label,
                "source": source_label,
                "drive_type": "magnet",
                "size_bytes": size_bytes,
            }
        )
    return out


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
            from app.core.net_safety import safe_http_request_bounded

            params: dict[str, Any] = {"t": "search", "q": keyword, "limit": 50 if deep else 30}
            if apikey:
                params["apikey"] = apikey
            r, body_bytes = safe_http_request_bounded(
                requests,
                "GET",
                server,
                params=params,
                timeout=(12, 25),
                max_bytes=10 * 1024 * 1024,
                max_redirects=0,
            )
            r.raise_for_status()
            xml_text = body_bytes.decode(r.encoding or "utf-8", errors="replace")
            items = _parse_xml_magnet_items(xml_text, source_label=self.display_name, keyword=keyword, filter_by_keyword=False)
            elapsed = int((_t.monotonic() - started) * 1000)
            return ProviderResult(items=items, elapsed_ms=elapsed)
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
        errors: list[str] = []
        last_status_code: int | None = None
        last_retry_after: float | None = None
        seen: set[str] = set()
        encoded_q = quote_plus(str(keyword or "").strip())

        for raw_url in feed_urls[:10]:
            has_placeholder = "{q}" in raw_url
            target_url = raw_url.replace("{q}", encoded_q) if has_placeholder else raw_url
            try:
                from app.core.net_safety import safe_http_request_bounded

                r, body_bytes = safe_http_request_bounded(
                    requests,
                    "GET",
                    target_url,
                    headers={"User-Agent": "Mozilla/5.0 (compatible; cloudautostrm/2.36)"},
                    timeout=(10, 20),
                    max_bytes=10 * 1024 * 1024,
                    max_redirects=0,
                )
                r.raise_for_status()
                xml_text = body_bytes.decode(r.encoding or "utf-8", errors="replace")
                parsed = _parse_xml_magnet_items(
                    xml_text,
                    source_label=self.display_name,
                    keyword=keyword,
                    filter_by_keyword=(not has_placeholder),
                )
                for it in parsed:
                    ck = str(it.get("shareurl") or "").split("&")[0].lower()
                    if ck and ck not in seen:
                        seen.add(ck)
                        merged.append(it)
            except Exception as exc:
                sc, ra = _extract_http_error_meta(exc)
                if sc is not None:
                    last_status_code = sc
                if ra is not None:
                    last_retry_after = ra
                errors.append(f"{target_url[:60]}: {type(exc).__name__}")
                logger.debug("magnet_rss feed failed url=%s err=%s", target_url[:80], exc)

        elapsed = int((_t.monotonic() - started) * 1000)
        if not merged and errors:
            return ProviderResult(
                items=[],
                error=f"磁力 RSS 拉取失败（{len(errors)}/{len(feed_urls)}）：{errors[0]}",
                error_class="FeedFetchError",
                elapsed_ms=elapsed,
                status_code=last_status_code,
                retry_after_seconds=last_retry_after,
            )
        return ProviderResult(items=merged, elapsed_ms=elapsed)


DEFAULT_JUYING_SERVER = "https://www.jying.top"


def _append_extract_code(share_link: str, code: str) -> str:
    url = str(share_link or "").strip()
    pwd = str(code or "").strip()
    if not url or not pwd:
        return url
    if "pwd=" in url.lower() or "password=" in url.lower():
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}pwd={pwd}"


def _juying_resource_to_item(res: dict[str, Any], *, movie_title: str = "", source_label: str = "聚影（jying.top）") -> dict[str, Any] | None:
    if not isinstance(res, dict):
        return None
    raw_link = str(res.get("share_link") or res.get("url") or "").strip()
    if not raw_link:
        return None
    pwd = str(res.get("extraction_code") or res.get("pwd") or res.get("password") or "").strip()
    shareurl = _append_extract_code(raw_link, pwd)
    title = str(res.get("movie_title") or movie_title or res.get("title") or "").strip()
    desc = str(res.get("description") or "").strip()
    file_size = str(res.get("file_size") or "").strip()
    rtype = str(res.get("resource_type") or res.get("drive_type") or "").strip()
    dt = _normalize_drive_type(rtype)
    if not dt:
        low_u = shareurl.lower()
        if any(h in low_u for h in ("115.com", "115cdn.com", "anxia.com")):
            dt = "115"
        elif "pan.quark.cn" in low_u:
            dt = "quark"
        elif "drive.uc.cn" in low_u:
            dt = "uc"
        elif "cloud.189.cn" in low_u:
            dt = "cloud189"
        elif "pan.baidu.com" in low_u:
            dt = "baidu"
        elif "alipan.com" in low_u or "aliyundrive.com" in low_u:
            dt = "aliyun"
        elif "123pan" in low_u or "123684" in low_u or "123865" in low_u:
            dt = "123pan"
        elif "caiyun.139.com" in low_u or "yun.139.com" in low_u:
            dt = "cloud139"
        elif low_u.startswith("magnet:?"):
            dt = "magnet"
    display_title = title or desc or shareurl
    if desc and title and desc not in title:
        display_title = f"{title} {desc}"[:220]
    if file_size and file_size not in display_title:
        display_title = f"{display_title} [{file_size}]"[:240]
    return {
        "taskname": display_title,
        "shareurl": shareurl,
        "content": desc or file_size or None,
        "datetime": _iso_to_cst(res.get("added_at") or res.get("updated_at") or res.get("created_at")),
        "channel": str(res.get("provider") or "juying").strip() or "juying",
        "source": source_label,
        "source_key": "juying",
        "drive_type": dt,
    }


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
            from app.core.net_safety import validate_outbound_url

            server = validate_outbound_url(raw_server, resolve_dns=True).rstrip("/")
        except ValueError as exc:
            return ProviderResult(error=f"聚影站点地址不合法：{exc}", error_class="InvalidConfig", elapsed_ms=0)
        app_id = str(cfg.get("username") or "").strip()
        api_key = str(cfg.get("token") or "").strip()
        if not api_key:
            return ProviderResult(
                error="未配置聚影 API Key（请在「设置 → 资源搜索 → 聚影（jying.top）」填入个人 X-API-Key）",
                elapsed_ms=0,
            )

        base_headers = {"User-Agent": "Mozilla/5.0 (compatible; cloudautostrm/2.36)", "Accept": "application/json"}
        proxies = _resolve_juying_proxies(server)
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
            ok_quota, quota_err = _throttle_authenticated_site("juying")
            if not ok_quota:
                return ProviderResult(
                    error=quota_err,
                    error_class="RateLimited",
                    elapsed_ms=int((_t.monotonic() - started) * 1000),
                )
            if app_id:
                # 开发者 App 模式：优先单请求直出聚合搜索
                headers = {**base_headers, "X-App-Id": app_id, "X-App-Key": api_key}
                r = requests.get(
                    f"{server}/api/dev/search/aggregate/",
                    params={
                        "q": keyword,
                        "source": "all",
                        "fuzzy": "true",
                        "local_limit": 12 if deep else 8,
                        "pansou_limit": 30 if deep else 20,
                    },
                    headers=headers,
                    proxies=proxies,
                    timeout=EXTERNAL_TIMEOUT,
                    allow_redirects=False,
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
                if r.status_code in (401, 403):
                    return ProviderResult(
                        error="聚影开发者凭据（X-App-Id / X-App-Key）无效或已撤销",
                        error_class="AuthFailed",
                        elapsed_ms=int((_t.monotonic() - started) * 1000),
                    )
                r.raise_for_status()
                body = r.json() if r.text.strip().startswith("{") else {}
                for res in body.get("resources") or []:
                    _append_res(res)
                if not items:
                    for mv in (body.get("movies") or [])[: (4 if deep else 3)]:
                        mid = mv.get("id")
                        if not mid:
                            continue
                        ok_sub, _ = _throttle_authenticated_site("juying")
                        if not ok_sub:
                            break
                        rr = requests.get(
                            f"{server}/api/dev/movie/{mid}/resources/",
                            headers=headers,
                            proxies=proxies,
                            timeout=(8, 12),
                            allow_redirects=False,
                        )
                        if rr.status_code in (401, 403, 429):
                            logger.warning("juying dev detail hit status=%s, aborting fan-out", rr.status_code)
                            break
                        if rr.status_code == 200 and rr.text.strip().startswith("{"):
                            for res in (rr.json() or {}).get("resources") or []:
                                _append_res(res, movie_title=str(mv.get("title") or ""))
            else:
                # v2.37.11: 个人 API Key 模式全局单并发串行 + 严格收紧详情扇出（默认仅查最匹配 1 部 / 深度 2 部），防触发聚影风控
                detail_limit = _juying_personal_detail_limit(deep)
                headers = {**base_headers, "X-API-Key": api_key}
                with _JUYING_PERSONAL_KEY_LOCK:
                    r = requests.get(
                        f"{server}/api/read/v1/movies/",
                        params={"q": keyword, "page_size": max(detail_limit + 1, 4 if deep else 2)},
                        headers=headers,
                        proxies=proxies,
                        timeout=EXTERNAL_TIMEOUT,
                        allow_redirects=False,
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
                    r.raise_for_status()
                    body = r.json() if r.text.strip().startswith("{") else {}
                    movies = body.get("results") or body.get("movies") or []
                    for mv in movies[:detail_limit]:
                        if not isinstance(mv, dict) or not mv.get("id"):
                            continue
                        ok_sub, _ = _throttle_authenticated_site("juying")
                        if not ok_sub:
                            break
                        mid = mv["id"]
                        mtitle = str(mv.get("title") or "").strip()
                        rr = requests.get(
                            f"{server}/api/read/v1/movie/{mid}/resources/",
                            headers=headers,
                            proxies=proxies,
                            timeout=(8, 12),
                            allow_redirects=False,
                        )
                        if rr.status_code in (401, 403, 429):
                            logger.warning("juying read detail hit status=%s, aborting fan-out", rr.status_code)
                            break
                        if rr.status_code == 200 and rr.text.strip().startswith("{"):
                            for res in (rr.json() or {}).get("resources") or []:
                                _append_res(res, movie_title=mtitle)
            elapsed = int((_t.monotonic() - started) * 1000)
            return ProviderResult(items=items, elapsed_ms=elapsed)
        except Exception as exc:
            elapsed = int((_t.monotonic() - started) * 1000)
            err_msg, err_cls, dbg = _sanitize_provider_error(self.display_name, exc, key=self.key)
            return ProviderResult(error=err_msg, error_class=err_cls, detail_debug=dbg, elapsed_ms=elapsed)


DEFAULT_RE0_SERVER = "https://re0.me"
_RE0_SHARE_URL_RE = re.compile(
    r"(?:"
    r"https?://(?:pan\.quark\.cn|drive\.uc\.cn|cloud\.189\.cn|pan\.baidu\.com|www\.alipan\.com|www\.aliyundrive\.com|www\.123pan\.com|www\.123684\.com|www\.123865\.com|115\.com|115cdn\.com|anxia\.com|caiyun\.139\.com|yun\.139\.com)/s/[A-Za-z0-9_\-?&=%#/.]+"
    r"|https?://cloud\.189\.cn/(?:t|web/share)\S+"
    r"|magnet:\?xt=urn:btih:[A-Za-z0-9]{32,40}[^\s\"'<>]*"
    r")",
    re.IGNORECASE,
)
_RE0_PWD_NEAR_RE = re.compile(r"(?:提取码|访问码|密码|pwd)\s*[:：=]\s*([A-Za-z0-9]{4,8})", re.IGNORECASE)
_RE0_MEDIA_HREF_RE = re.compile(r"""href=["'](/(?:movie|tv)/[A-Za-z0-9_\-]{6,64})["']""", re.IGNORECASE)


def is_cloudflare_challenge_response(resp: Any) -> bool:
    """检测是否命中 Cloudflare Turnstile / 防护挑战页（绝不绕过，如实提示）。"""
    status = int(getattr(resp, "status_code", 0) or 0)
    hdrs = getattr(resp, "headers", None) or {}
    cf_mit = str(hdrs.get("cf-mitigated") or hdrs.get("CF-Mitigated") or "").lower()
    text = str(getattr(resp, "text", "") or "")[:4000].lower()
    if "challenge" in cf_mit:
        return True
    if status in (403, 503) and any(
        sig in text
        for sig in (
            "challenges.cloudflare.com",
            "cf-turnstile",
            "just a moment",
            "正在进行安全验证",
            "attention required! | cloudflare",
        )
    ):
        return True
    return False


def looks_like_cookie_header(secret: str) -> bool:
    s = str(secret or "").strip()
    if not s:
        return False
    return ("=" in s and ";" in s) or any(k in s.lower() for k in ("cf_clearance=", "session=", "token=", "__secure-"))


def resolve_juying_proxies(server: str) -> dict[str, str] | None:
    try:
        from app.core.outbound import build_proxies

        return build_proxies("juying", target_url=server)
    except Exception as exc:
        logger.debug("juying resolve outbound proxy skipped: %s", exc)
        return None


_resolve_juying_proxies = resolve_juying_proxies


def _resolve_re0_proxies(server: str) -> dict[str, str] | None:
    try:
        from app.core.outbound import build_proxies

        return build_proxies("re0", target_url=server) or build_proxies("subreq", target_url=server)
    except Exception as exc:
        logger.debug("re0 resolve outbound proxy skipped: %s", exc)
        return None


def _extract_re0_links_from_html(html_text: str, *, page_title: str = "", source_label: str = "RE0 / 影巢 (re0.me)") -> list[dict[str, Any]]:
    text = str(html_text or "")
    if not text:
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for m in _RE0_SHARE_URL_RE.finditer(text):
        raw_url = m.group(0).rstrip(".,);]}\"'\\")
        if not raw_url:
            continue
        snippet = text[m.end() : min(len(text), m.end() + 80)]
        pwd_m = _RE0_PWD_NEAR_RE.search(snippet)
        pwd = pwd_m.group(1) if pwd_m else ""
        full_url = _append_extract_code(raw_url, pwd)
        if full_url in seen:
            continue
        seen.add(full_url)
        item = _juying_resource_to_item(
            {"share_link": full_url, "movie_title": page_title or "RE0 资源", "provider": "re0"},
            movie_title=page_title,
            source_label=source_label,
        )
        if item:
            item["source_key"] = "re0"
            item["channel"] = "re0"
            out.append(item)
    return out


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
            from app.core.net_safety import validate_outbound_url

            server = validate_outbound_url(raw_server, resolve_dns=True).rstrip("/")
        except ValueError as exc:
            return ProviderResult(error=f"RE0 站点地址不合法：{exc}", error_class="InvalidConfig", elapsed_ms=0)
        cred = str(cfg.get("token") or "").strip()
        if not cred:
            return ProviderResult(
                error="未配置 RE0 (re0.me) Cookie 或 OpenAPI Key（请在「设置 → 资源搜索 → RE0」配置）",
                elapsed_ms=0,
            )

        proxies = _resolve_re0_proxies(server)
        base_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        items: list[dict[str, Any]] = []
        seen_urls: set[str] = set()

        try:
            ok_quota, quota_err = _throttle_authenticated_site("re0")
            if not ok_quota:
                return ProviderResult(
                    error=quota_err,
                    error_class="RateLimited",
                    elapsed_ms=int((_t.monotonic() - started) * 1000),
                )
            if not looks_like_cookie_header(cred):
                # OpenAPI / 第三方兼容网关模式（X-API-Key / Bearer）
                headers = {
                    **base_headers,
                    "Accept": "application/json",
                    "X-API-Key": cred,
                    "Authorization": f"Bearer {cred}",
                }
                r = requests.get(
                    f"{server}/api/open/search",
                    params={"q": keyword, "query": keyword, "page": 1, "page_size": 20 if deep else 10},
                    headers=headers,
                    proxies=proxies,
                    timeout=EXTERNAL_TIMEOUT,
                    allow_redirects=False,
                )
                if is_cloudflare_challenge_response(r):
                    return ProviderResult(
                        error="RE0 (re0.me) 触发 Cloudflare 安全验证或地区 IP 限制，请检查出站代理或使用开放网关",
                        error_class="CloudflareChallenge",
                        elapsed_ms=int((_t.monotonic() - started) * 1000),
                    )
                if r.status_code == 429:
                    ra = _extract_retry_after_from_response(r) or 60.0
                    return ProviderResult(
                        error="RE0 接口触发频率限制（HTTP 429），已自动暂停本次检索",
                        error_class="RateLimited",
                        elapsed_ms=int((_t.monotonic() - started) * 1000),
                        status_code=429,
                        retry_after_seconds=ra,
                    )
                if r.status_code in (401, 403):
                    return ProviderResult(
                        error="RE0 OpenAPI Key 无效或无权限",
                        error_class="AuthFailed",
                        elapsed_ms=int((_t.monotonic() - started) * 1000),
                    )
                r.raise_for_status()
                body = r.json() if r.text.strip().startswith("{") else {}
                raw_list = body.get("data") or body.get("resources") or body.get("results") or []
                if isinstance(raw_list, dict):
                    raw_list = raw_list.get("items") or raw_list.get("resources") or raw_list.get("results") or []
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
                        source_label=self.display_name,
                    )
                    if it and it["shareurl"] not in seen_urls:
                        seen_urls.add(it["shareurl"])
                        it["source_key"] = "re0"
                        items.append(it)
                return ProviderResult(items=items, elapsed_ms=int((_t.monotonic() - started) * 1000))

            # 浏览器 Cookie Web 检索模式：GET /search?tab=media&query=... -> 详情页公开直链提取
            headers = {**base_headers, "Cookie": cred, "Referer": f"{server}/"}
            r = requests.get(
                f"{server}/search",
                params={"tab": "media", "query": keyword, "page": 1, "type": "multi"},
                headers=headers,
                proxies=proxies,
                timeout=EXTERNAL_TIMEOUT,
                allow_redirects=False,
            )
            if is_cloudflare_challenge_response(r):
                return ProviderResult(
                    error="RE0 (re0.me) 触发 Cloudflare 安全验证或 cf_clearance 已过期，请配置海外出站代理并更新浏览器 Cookie",
                    error_class="CloudflareChallenge",
                    elapsed_ms=int((_t.monotonic() - started) * 1000),
                )
            if r.status_code == 429:
                ra = _extract_retry_after_from_response(r) or 60.0
                return ProviderResult(
                    error="RE0 触发频率限制（HTTP 429），已自动暂停本次检索",
                    error_class="RateLimited",
                    elapsed_ms=int((_t.monotonic() - started) * 1000),
                    status_code=429,
                    retry_after_seconds=ra,
                )
            if r.status_code in (401, 403):
                return ProviderResult(
                    error="RE0 浏览器 Cookie 已失效或无权访问，请重新复制 Cookie",
                    error_class="AuthFailed",
                    elapsed_ms=int((_t.monotonic() - started) * 1000),
                )
            r.raise_for_status()
            html_search = r.text or ""
            for it in _extract_re0_links_from_html(html_search, page_title=keyword, source_label=self.display_name):
                if it["shareurl"] not in seen_urls:
                    seen_urls.add(it["shareurl"])
                    items.append(it)

            detail_paths: list[str] = []
            for m in _RE0_MEDIA_HREF_RE.finditer(html_search):
                p = m.group(1)
                if p not in detail_paths:
                    detail_paths.append(p)
            for dp in detail_paths[: (4 if deep else 2)]:
                ok_sub, _ = _throttle_authenticated_site("re0")
                if not ok_sub:
                    break
                dr = requests.get(
                    f"{server}{dp}",
                    headers=headers,
                    proxies=proxies,
                    timeout=(8, 12),
                    allow_redirects=False,
                )
                if is_cloudflare_challenge_response(dr) or dr.status_code in (401, 403, 429):
                    logger.warning("re0 detail hit status=%s/cf, aborting fan-out", getattr(dr, "status_code", 0))
                    break
                if dr.status_code != 200:
                    continue
                dhtml = dr.text or ""
                title_m = re.search(r"<title[^>]*>(.*?)</title>", dhtml, re.IGNORECASE | re.DOTALL)
                ptitle = re.sub(r"\s*[-|–]\s*RE0.*$", "", title_m.group(1).strip(), flags=re.IGNORECASE) if title_m else keyword
                for it in _extract_re0_links_from_html(dhtml, page_title=ptitle or keyword, source_label=self.display_name):
                    if it["shareurl"] not in seen_urls:
                        seen_urls.add(it["shareurl"])
                        items.append(it)

            return ProviderResult(items=items, elapsed_ms=int((_t.monotonic() - started) * 1000))
        except Exception as exc:
            elapsed = int((_t.monotonic() - started) * 1000)
            err_msg, err_cls, dbg = _sanitize_provider_error(self.display_name, exc, key=self.key)
            return ProviderResult(error=err_msg, error_class=err_cls, detail_debug=dbg, elapsed_ms=elapsed)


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
            from app.db.session import SessionLocal
            from app.services.telegram_user_monitor import search_user_messages

            with SessionLocal() as db:
                res = search_user_messages(
                    db,
                    keyword=keyword,
                    limit=40 if deep else 25,
                    scope=scope,
                )
            elapsed = int((time.monotonic() - started) * 1000)
            if not isinstance(res, dict) or not res.get("ok"):
                err_msg = str((res or {}).get("error") or "Telegram 频道搜索失败")
                flood_s = (res or {}).get("flood_wait_seconds")
                if flood_s is not None:
                    return ProviderResult(
                        error=err_msg,
                        error_class="RateLimited",
                        elapsed_ms=elapsed,
                        retry_after_seconds=float(flood_s),
                    )
                if "未绑定" in err_msg or "尚未勾选" in err_msg:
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
register_provider(CloudSaverProvider())
register_provider(PanSouProvider())
register_provider(JuyingProvider())
register_provider(Re0Provider())
register_provider(TorznabProvider())
register_provider(MagnetRssProvider())
register_provider(TelegramUserSearchProvider())
