"""自研 `/dl2/` 播放通道基础类型、异常、TTL 缓存、Single-Flight、统计收集与纯工具函数。"""

from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import logging
import mimetypes
import os
import re
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

import requests

from app.core.settings import settings

logger = logging.getLogger(__name__)

@dataclass(frozen=True, slots=True)
class Dl2DriveSpec:
    drive_key: str
    drive_type: str
    label: str
    mode: str = "redirect"  # "redirect" (307 真 302) | "proxy" (服务端 Range 流式反代 + 片头片尾快缓)
    ua_bound: bool = False
    follow_cdn_hop: bool = False
    default_ttl: int = 1200
    note: str = ""


DL2_DRIVE_SPECS: dict[str, Dl2DriveSpec] = {
    "189": Dl2DriveSpec(
        drive_key="189",
        drive_type="cloud189",
        label="天翼云盘",
        mode="redirect",
        ua_bound=False,
        follow_cdn_hop=True,
        default_ttl=1800,
        note="网页 Cookie 直出真 302（>950MB 自动短路直调 getFileInfo）",
    ),
    "115": Dl2DriveSpec(
        drive_key="115",
        drive_type="115",
        label="115 网盘",
        mode="redirect",
        ua_bound=True,
        follow_cdn_hop=False,
        default_ttl=1200,
        note="m115 proapi 直链，按播放器 User-Agent 独立分桶缓存防 403",
    ),
    "139": Dl2DriveSpec(
        drive_key="139",
        drive_type="cloud139",
        label="中国移动云盘",
        mode="redirect",
        ua_bound=False,
        follow_cdn_hop=False,
        default_ttl=1200,
        note="hcy/file/getDownloadUrl 真 302 直链",
    ),
    "123": Dl2DriveSpec(
        drive_key="123",
        drive_type="123pan",
        label="123 云盘",
        mode="redirect",
        ua_bound=False,
        follow_cdn_hop=False,
        default_ttl=1200,
        note="download_info 签名 + params 解包提取最终直链",
    ),
    "aliyun": Dl2DriveSpec(
        drive_key="aliyun",
        drive_type="aliyun",
        label="阿里云盘",
        mode="redirect",
        ua_bound=False,
        follow_cdn_hop=False,
        default_ttl=900,
        note="优先开放平台 openFile/getDownloadUrl，回退 v2 直链",
    ),
    "quark": Dl2DriveSpec(
        drive_key="quark",
        drive_type="quark",
        label="夸克网盘",
        mode="proxy",
        ua_bound=False,
        follow_cdn_hop=False,
        default_ttl=600,
        note="服务端 Range 流式反代 + 长连接池 + 片头 2MB/片尾 1MB 内存快缓",
    ),
    "uc": Dl2DriveSpec(
        drive_key="uc",
        drive_type="uc",
        label="UC 网盘",
        mode="proxy",
        ua_bound=False,
        follow_cdn_hop=False,
        default_ttl=600,
        note="服务端 Range 流式反代 + 长连接池 + 片头 2MB/片尾 1MB 内存快缓",
    ),
    "guangya": Dl2DriveSpec(
        drive_key="guangya",
        drive_type="guangya",
        label="光鸭云盘",
        mode="proxy",
        ua_bound=False,
        follow_cdn_hop=False,
        default_ttl=600,
        note="服务端 Range 流式反代 + 长连接池 + 片头 2MB/片尾 1MB 内存快缓",
    ),
}

# v2.31.0: 8 大网盘全接入（5 盘真 302 + 3 盘流式反代）
DL2_SUPPORTED: dict[str, str] = {spec.drive_key: spec.drive_type for spec in DL2_DRIVE_SPECS.values()}

# 反向映射：DriveAccount.drive_type -> /dl2/{drive_key}
DL2_DRIVE_TYPE_TO_KEY: dict[str, str] = {spec.drive_type: spec.drive_key for spec in DL2_DRIVE_SPECS.values()}

# 保留字典常量向后兼容（v2.31.0 起 quark/uc/guangya 均已通过流式反代原生接入 /dl2/）
DL2_NON_REDIRECTABLE: dict[str, tuple[str, str]] = {}

_URL_SCRUB_RE = re.compile(r"(?:https?|socks(?:4a?|5h?))://\S+", re.IGNORECASE)
_STRM_DL_RE = re.compile(r"/dl2?/([^/]+)/([^?#]+)")
_NOT_FOUND_KEYWORDS = ("不存在", "目录", "路径段是文件")
_AUTH_EVICT_KEYWORDS = ("401", "403", "412", "invalidsessionkey", "session", "unauthorized", "token", "login", "登录", "鉴权", "失效")



class Dl2Error(Exception):
    def __init__(self, code: str, message: str, *, http_status: int, detail: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.detail = detail


class Dl2DisabledError(Dl2Error):
    def __init__(self) -> None:
        super().__init__("DL2_DISABLED", "旁路 302 通道已关闭（DL2_ENABLED=0）", http_status=503)


class Dl2DriveNotRedirectableError(Dl2Error):
    def __init__(self, drive: str) -> None:
        msg, hint = DL2_NON_REDIRECTABLE.get(
            drive,
            (
                f"{drive} 直链绑定登录会话，无法 302 重定向",
                f"请继续使用 /dl/{drive}/（dl302 代理）；S1 仅覆盖真 302 驱动（当前：天翼 189）",
            ),
        )
        super().__init__(
            "DL2_DRIVE_NOT_REDIRECTABLE",
            msg,
            http_status=501,
            detail=hint,
        )


class Dl2DriveUnsupportedError(Dl2Error):
    def __init__(self, drive: str) -> None:
        supported_text = " / ".join(sorted(DL2_SUPPORTED.keys()))
        super().__init__(
            "DL2_DRIVE_UNSUPPORTED",
            f"自研 302 暂不支持驱动：{drive}（当前支持：{supported_text}）",
            http_status=501,
        )


class Dl2InvalidPathError(Dl2Error):
    def __init__(self, message: str = "请求路径非法") -> None:
        super().__init__("DL2_INVALID_PATH", message, http_status=400)


class Dl2PathNotFoundError(Dl2Error):
    def __init__(self, message: str = "目标路径不存在或为目录") -> None:
        super().__init__("DL2_PATH_NOT_FOUND", message, http_status=404)


class Dl2NoAccountError(Dl2Error):
    def __init__(self, drive: str) -> None:
        super().__init__("DL2_NO_ACCOUNT", f"未找到可用的 {drive} 启用账号", http_status=503)


class Dl2UpstreamError(Dl2Error):
    def __init__(self, raw_message: str) -> None:
        from app.core.net_safety import mask_url_credentials

        pre_masked = mask_url_credentials(str(raw_message or "上游换链失败").strip())
        scrubbed = _URL_SCRUB_RE.sub("[redacted-url]", pre_masked)
        safe_detail = scrubbed[:200] if scrubbed else "上游换链失败"
        super().__init__("DL2_UPSTREAM_FAILED", "上游换链失败", http_status=502, detail=safe_detail)


class Dl2QuarkStreamingUnavailableError(Dl2Error):
    def __init__(self, raw_message: str = "夸克转码直链暂不可用") -> None:
        from app.core.net_safety import mask_url_credentials

        pre_masked = mask_url_credentials(str(raw_message or "夸克转码直链暂不可用").strip())
        scrubbed = _URL_SCRUB_RE.sub("[redacted-url]", pre_masked)
        safe_detail = scrubbed[:240] if scrubbed else "夸克转码直链暂不可用"
        super().__init__(
            "DL2_QUARK_STREAMING_UNAVAILABLE",
            "夸克转码直链暂不可用（已开启严格仅转码模式）",
            http_status=503,
            detail=safe_detail,
        )


@dataclass(frozen=True, slots=True)
class DirectLink:
    url: str
    fid: str
    account_name: str
    resolve_ms: float = 0.0
    hop_ms: float = 0.0
    mode: str = "redirect"
    upstream_headers: tuple[tuple[str, str], ...] = ()
    account_id: int = 0
    size: int = 0
    expires_at: float = 0.0
    quality: str = ""
    api_source: str = ""
    proxy_url: str = ""


_MEDIA_MIME_BY_EXT: dict[str, str] = {
    ".mkv": "video/x-matroska",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".ts": "video/mp2t",
    ".m2ts": "video/mp2t",
    ".webm": "video/webm",
    ".avi": "video/x-msvideo",
    ".mov": "video/quicktime",
    ".flv": "video/x-flv",
    ".wmv": "video/x-ms-wmv",
    ".iso": "application/octet-stream",
}
_CONTENT_RANGE_TOTAL_RE = re.compile(r"/(\d+)\s*$")


def guess_media_content_type(clean_path: str) -> str:
    lower = str(clean_path or "").strip().lower()
    for ext, mime in _MEDIA_MIME_BY_EXT.items():
        if lower.endswith(ext):
            return mime
    guessed, _ = mimetypes.guess_type(lower)
    return guessed or "application/octet-stream"


def _parse_url_expiry(url: str) -> float | None:
    """尝试从 CDN 预签名 URL 中提取精确过期时间戳（支持 AWS S3 v4 X-Amz-Date/Expires 及 Unix Expires）。"""
    text = str(url or "").strip()
    if not text:
        return None
    try:
        qs = parse_qs(urlsplit(text).query, keep_blank_values=False)
    except Exception as exc:
        logger.debug("dl2 parse url expiry failed: %s", exc)
        return None
    ci_qs = {k.lower(): v[0] for k, v in qs.items() if v}
    candidates: list[float] = []

    amz_date = ci_qs.get("x-amz-date")
    amz_exp = ci_qs.get("x-amz-expires")
    if amz_date and amz_exp and amz_exp.isdigit():
        try:
            dt = datetime.strptime(amz_date, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            candidates.append(dt.timestamp() + int(amz_exp))
        except ValueError as exc:
            logger.debug("dl2 parse x-amz-date failed: %s", exc)

    for key in ("expires", "expire", "x-oss-expires", "t", "e", "exp"):
        raw = ci_qs.get(key)
        if raw and raw.isdigit():
            raw_int = int(raw)
            val = float(raw_int) / 1000.0 if raw_int > 10_000_000_000 else float(raw_int)
            if 1_700_000_000.0 <= val <= 4_102_444_800.0:
                candidates.append(val)

    # 123pan CDN 常见 auth_key=<unix_ts>-<rand>-<uid>-<md5>
    auth_key = str(ci_qs.get("auth_key") or "").strip()
    if auth_key:
        head = auth_key.split("-", 1)[0].strip()
        if head.isdigit():
            val = float(int(head))
            if 1_700_000_000.0 <= val <= 4_102_444_800.0:
                candidates.append(val)

    return min(candidates) if candidates else None


def _compute_link_expires_at(url: str, ttl_seconds: float, *, now_ts: float | None = None) -> float:
    now = float(now_ts) if now_ts is not None else time.time()
    ttl_exp = now + max(5.0, float(ttl_seconds or 600.0))
    url_exp = _parse_url_expiry(url)
    if url_exp is not None and url_exp > now + 5.0:
        # 对带精确过期戳的直链预留 60s 安全缓冲（如 123pan 15 分钟链接），避免边界 403
        safe_url_exp = url_exp - 60.0 if (url_exp - now) > 90.0 else url_exp
        return min(ttl_exp, safe_url_exp)
    return ttl_exp


_HEAD_META_LOCK = threading.Lock()
_HEAD_META_CACHE: OrderedDict[tuple[str, str], tuple[float, int, str]] = OrderedDict()
_HEAD_META_CACHE_MAX = 4096
_HEAD_META_CACHE_TTL = 600.0


def clear_head_meta_cache() -> None:
    with _HEAD_META_LOCK:
        _HEAD_META_CACHE.clear()


def build_rfc5987_content_disposition(filename: str | None) -> str:
    """构造安全 RFC 5987 Content-Disposition（ASCII 回退 + UTF-8 filename*），阻断 CRLF/引号头注入。"""
    from urllib.parse import quote

    raw = str(filename or "").strip().replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = "".join(ch for ch in raw if ord(ch) >= 0x20 and ch not in ('"', "\r", "\n")).strip()
    if not cleaned:
        cleaned = "video"
    dot = cleaned.rfind(".")
    if dot > 0:
        raw_stem, raw_ext = cleaned[:dot], cleaned[dot:]
    else:
        raw_stem, raw_ext = cleaned, ""
    ascii_stem = "".join(
        ch if (32 <= ord(ch) < 127 and ch not in ('"', "\\", ";")) else "_"
        for ch in raw_stem
    ).strip("_ .")
    ascii_ext = (
        raw_ext
        if (raw_ext and all(32 <= ord(c) < 127 and c not in ('"', "\\", ";") for c in raw_ext))
        else ""
    )
    if not ascii_stem:
        ascii_stem = "video"
    ascii_fallback = f"{ascii_stem}{ascii_ext}"
    encoded = quote(cleaned, safe="")
    return f'inline; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


_HEAD_META_FORBIDDEN_CT = frozenset({"application/json", "application/xml", "text/xml", "application/xhtml+xml"})


def probe_redirect_head_meta(
    url: str,
    *,
    cached_size: int = 0,
    clean_path: str = "",
    user_agent: str = "",
    drive_key: str = "",
    fid: str = "",
) -> tuple[int | None, str]:
    """D-3 / M-14 / v2.60.0: 真 302 驱动收到 HEAD 时在服务端手动逐跳 SSRF 校验并探测 Content-Length / Content-Type，
    命中带界进程缓存 `(drive_key, fid_or_path) -> (total_size, content_type)` 时零额外上游请求。
    """
    content_type = guess_media_content_type(clean_path)
    if int(cached_size or 0) > 0:
        return int(cached_size), content_type
    dk = str(drive_key or "").strip().lower()
    fid_clean = str(fid or "").strip()
    if fid_clean.lower() == "unknown":
        fid_clean = ""
    fid_or_path = fid_clean or str(clean_path or "").strip()
    cache_key = (dk, fid_or_path) if (dk or fid_or_path) else None
    now_m = time.monotonic()
    if cache_key is not None:
        with _HEAD_META_LOCK:
            ent = _HEAD_META_CACHE.get(cache_key)
            if ent is not None:
                exp_m, c_size, c_ct = ent
                if now_m < exp_m and c_size > 0:
                    _HEAD_META_CACHE.move_to_end(cache_key)
                    return c_size, c_ct
                _HEAD_META_CACHE.pop(cache_key, None)

    def _remember(total_val: int, ct_val: str) -> tuple[int, str]:
        if cache_key is not None and total_val > 0:
            with _HEAD_META_LOCK:
                _HEAD_META_CACHE[cache_key] = (time.monotonic() + _HEAD_META_CACHE_TTL, int(total_val), ct_val)
                _HEAD_META_CACHE.move_to_end(cache_key)
                while len(_HEAD_META_CACHE) > _HEAD_META_CACHE_MAX:
                    _HEAD_META_CACHE.popitem(last=False)
        return int(total_val), ct_val

    base_headers: dict[str, str] = {"Range": "bytes=0-0"}
    if user_agent:
        base_headers["User-Agent"] = user_agent
    resp = None
    try:
        from app.core.net_safety import validate_outbound_url
        from app.services import dl2_redirect as _dl2

        cur_url = str(url or "").strip()
        p0 = urlsplit(cur_url)
        initial_origin = f"{p0.scheme.lower()}://{p0.netloc.lower()}" if p0.scheme and p0.netloc else ""
        get_fn = getattr(_dl2._HOP_SESSION, "get", None)
        is_mocked = bool(get_fn is not None and "unittest.mock" in str(type(get_fn).__module__ or ""))
        for _hop in range(6):
            validate_outbound_url(
                cur_url,
                allow_private_networks=False,
                allow_loopback=False,
                resolve_dns=(not is_mocked),
            )
            p_cur = urlsplit(cur_url)
            cur_origin = f"{p_cur.scheme.lower()}://{p_cur.netloc.lower()}" if p_cur.scheme and p_cur.netloc else ""
            req_headers = dict(base_headers)
            if initial_origin and cur_origin and cur_origin != initial_origin:
                for sensitive in ("Cookie", "cookie", "Authorization", "authorization", "Referer", "referer"):
                    req_headers.pop(sensitive, None)
            resp = _dl2._HOP_SESSION.get(
                cur_url,
                headers=req_headers,
                allow_redirects=False,
                stream=True,
                timeout=(3.0, 5.0),
            )
            status_code = int(getattr(resp, "status_code", 0) or 0)
            if status_code in (301, 302, 303, 307, 308):
                loc = str(resp.headers.get("Location") or resp.headers.get("location") or "").strip()
                try:
                    resp.close()
                except Exception as close_exc:
                    logger.debug("dl2 head probe redirect close failed: %s", close_exc)
                resp = None
                if not loc:
                    return None, content_type
                cur_url = urljoin(cur_url, loc)
                continue
            if status_code not in (200, 206):
                break
            ct = str(resp.headers.get("Content-Type") or "").split(";", 1)[0].strip()
            ct_low = ct.lower()
            if ct_low and (ct_low.startswith("text/") or ct_low in _HEAD_META_FORBIDDEN_CT):
                break
            if ct and ct_low != "application/octet-stream":
                content_type = ct
            cr = str(resp.headers.get("Content-Range") or "").strip()
            m = _CONTENT_RANGE_TOTAL_RE.search(cr)
            if m:
                total = int(m.group(1))
                if total > 0:
                    return _remember(total, content_type)
            if status_code == 200:
                cl = str(resp.headers.get("Content-Length") or "").strip()
                if cl.isdigit() and int(cl) > 0:
                    return _remember(int(cl), content_type)
            break
    except Exception as exc:
        logger.debug("dl2 head fallback range probe failed: %s", f"{type(exc).__name__}: {exc}")
    finally:
        if resp is not None:
            try:
                resp.close()
            except Exception as close_exc:
                logger.debug("dl2 head probe close failed: %s", close_exc)
    return None, content_type


class _MemoryTTLCache:
    """v2.21 R2-136 ②：线程安全、零外部依赖的进程内有界 LRU+TTL 缓存（默认 maxsize=4096, ttl=1800s，支持 prewarm 标记）。"""

    def __init__(self, maxsize: int = 4096):
        self._maxsize = max(16, int(maxsize))
        self._lock = threading.Lock()
        # key -> (expires_at, link, from_prewarm, prewarm_consumed)
        self._store: OrderedDict[tuple[Any, ...], tuple[float, DirectLink, bool, bool]] = OrderedDict()

    def get(self, key: tuple[Any, ...]) -> DirectLink | None:
        link, _ = self.get_with_state(key, consume_prewarm=False)
        return link

    def get_with_state(self, key: tuple[Any, ...], *, consume_prewarm: bool = True) -> tuple[DirectLink | None, str]:
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None, "miss"
            expires_at, link, from_prewarm, prewarm_consumed = entry
            if now >= expires_at:
                self._store.pop(key, None)
                return None, "miss"
            self._store.move_to_end(key)
            if from_prewarm and not prewarm_consumed:
                if consume_prewarm:
                    self._store[key] = (expires_at, link, True, True)
                return link, "prewarm"
            return link, "hit"

    def has_valid(self, key: tuple[Any, ...]) -> bool:
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return False
            if now >= entry[0]:
                self._store.pop(key, None)
                return False
            return True

    def set(
        self,
        key: tuple[Any, ...],
        value: DirectLink,
        *,
        ttl_seconds: float,
        from_prewarm: bool = False,
    ) -> None:
        ttl = max(1.0, float(ttl_seconds or 1800.0))
        expires_at = time.monotonic() + ttl
        with self._lock:
            self._store[key] = (expires_at, value, bool(from_prewarm), False)
            self._store.move_to_end(key)
            while len(self._store) > self._maxsize:
                self._store.popitem(last=False)

    def pop(self, key: tuple[Any, ...]) -> None:
        with self._lock:
            self._store.pop(key, None)

    def evict_account_path(self, account_id: int, clean_path: str) -> int:
        """仅逐出指定账号与路径对应的缓存键，避免单次上游 401/403 清空全站直链缓存。"""
        aid = int(account_id or 0)
        removed = 0
        with self._lock:
            to_remove = [
                k
                for k in self._store
                if (len(k) >= 2 and k[0] == aid and k[1] == clean_path)
                or (len(k) >= 3 and k[0] == "cas" and k[2] == clean_path)
            ]
            for k in to_remove:
                self._store.pop(k, None)
                removed += 1
        on_evict = getattr(self, "_on_evict_path", None)
        if callable(on_evict):
            on_evict(aid, clean_path)
        return removed

    def evict_account(self, account_id: int) -> int:
        """v2.54.0: 按单账号精确逐出直链缓存，避免 50 账号场景下单号令牌刷新引发全库缓存雪崩。"""
        aid = int(account_id or 0)
        if aid <= 0:
            return 0
        removed = 0
        with self._lock:
            to_remove = [k for k in self._store if len(k) >= 1 and k[0] == aid]
            for k in to_remove:
                self._store.pop(k, None)
                removed += 1
        on_evict_acc = getattr(self, "_on_evict_account", None)
        if callable(on_evict_acc):
            on_evict_acc(aid)
        return removed

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
        on_clear = getattr(self, "_on_clear", None)
        if callable(on_clear):
            on_clear()

    def size(self) -> int:
        now = time.monotonic()
        with self._lock:
            expired = [k for k, v in self._store.items() if now >= v[0]]
            for k in expired:
                self._store.pop(k, None)
            return len(self._store)


class _NegativeTTLCache:
    """进程内有界短期负缓存（仅缓存确定性 404/无账号，默认 TTL 20s，抑制 Emby/ffprobe 重复打穿 DB 与上游）。"""

    CACHEABLE_CODES = frozenset({"DL2_PATH_NOT_FOUND", "DL2_NO_ACCOUNT"})

    def __init__(self, maxsize: int = 1024, ttl_seconds: float = 20.0):
        self._maxsize = max(16, int(maxsize))
        self._ttl_seconds = max(1.0, float(ttl_seconds))
        self._lock = threading.Lock()
        # key -> (expires_at, code, message, http_status)
        self._store: OrderedDict[tuple[Any, ...], tuple[float, str, str, int]] = OrderedDict()
        self._hits = 0
        self._misses = 0

    def get(self, key: tuple[Any, ...]) -> tuple[str, str, int] | None:
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                self._misses += 1
                return None
            expires_at, code, message, http_status = entry
            if now >= expires_at:
                self._store.pop(key, None)
                self._misses += 1
                return None
            self._store.move_to_end(key)
            self._hits += 1
            return code, message, http_status

    def set(
        self,
        key: tuple[Any, ...],
        *,
        code: str,
        message: str,
        http_status: int,
        ttl_seconds: float | None = None,
    ) -> None:
        if code not in self.CACHEABLE_CODES:
            return
        ttl = max(1.0, float(ttl_seconds if ttl_seconds is not None else self._ttl_seconds))
        expires_at = time.monotonic() + ttl
        with self._lock:
            self._store[key] = (expires_at, str(code), str(message)[:240], int(http_status))
            self._store.move_to_end(key)
            while len(self._store) > self._maxsize:
                self._store.popitem(last=False)

    def evict_account_path(self, account_id: int, clean_path: str) -> int:
        aid = int(account_id or 0)
        removed = 0
        with self._lock:
            to_remove = [
                k
                for k in self._store
                if (len(k) >= 2 and k[1] == clean_path and (aid <= 0 or k[0] == aid or len(k) < 3 or k[2] in (0, aid)))
            ]
            for k in to_remove:
                self._store.pop(k, None)
                removed += 1
        return removed

    def evict_account(self, account_id: int) -> int:
        aid = int(account_id or 0)
        if aid <= 0:
            return 0
        removed = 0
        with self._lock:
            to_remove = [
                k
                for k in self._store
                if (len(k) >= 1 and k[0] == aid) or (len(k) >= 3 and k[2] == aid)
            ]
            for k in to_remove:
                self._store.pop(k, None)
                removed += 1
        return removed

    def clear(self) -> None:
        with self._lock:
            self._store.clear()

    def reset_stats(self) -> None:
        with self._lock:
            self._store.clear()
            self._hits = 0
            self._misses = 0

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            expired = [k for k, v in self._store.items() if now >= v[0]]
            for k in expired:
                self._store.pop(k, None)
            by_code: dict[str, int] = {}
            for _k, v in self._store.items():
                by_code[v[1]] = int(by_code.get(v[1], 0)) + 1
            return {
                "enabled": True,
                "ttl_sec": int(self._ttl_seconds),
                "size": len(self._store),
                "hits": self._hits,
                "misses": self._misses,
                "entries_by_code": by_code,
            }


class _AdapterTTLCache:
    """v2.20 R2-136: 线程安全的按 account_id 缓存适配器实例（默认 maxsize=8, ttl=300s）。"""

    def __init__(self, maxsize: int = 8, ttl_seconds: float = 300.0):
        self._maxsize = max(1, int(maxsize))
        self._ttl_seconds = max(1.0, float(ttl_seconds))
        self._lock = threading.Lock()
        self._store: OrderedDict[int, tuple[float, Any]] = OrderedDict()

    def get(self, account_id: int) -> Any | None:
        key = int(account_id)
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            expires_at, adapter = entry
            if now >= expires_at:
                self._store.pop(key, None)
                return None
            self._store.move_to_end(key)
            return adapter

    def set(self, account_id: int, adapter: Any, *, ttl_seconds: float | None = None) -> None:
        key = int(account_id)
        ttl = max(1.0, float(ttl_seconds if ttl_seconds is not None else self._ttl_seconds))
        expires_at = time.monotonic() + ttl
        evicted_keys: list[int] = []
        with self._lock:
            self._store[key] = (expires_at, adapter)
            self._store.move_to_end(key)
            while len(self._store) > self._maxsize:
                old_key, _ = self._store.popitem(last=False)
                evicted_keys.append(int(old_key))
        for old_key in evicted_keys:
            from app.services import dl2_redirect as _dl2

            _dl2._discard_adapter_init_lock(old_key)

    def pop(self, account_id: int) -> None:
        aid = int(account_id)
        with self._lock:
            self._store.pop(aid, None)
        from app.services import dl2_redirect as _dl2

        _dl2._discard_adapter_init_lock(aid)

    def clear(self) -> None:
        with self._lock:
            keys = list(self._store.keys())
            self._store.clear()
        from app.services import dl2_redirect as _dl2

        for aid in keys:
            _dl2._discard_adapter_init_lock(int(aid))

    def size(self) -> int:
        now = time.monotonic()
        with self._lock:
            expired = [k for k, (exp, _) in self._store.items() if now >= exp]
            for k in expired:
                self._store.pop(k, None)
            return len(self._store)


_SF_UNSET = object()


class _InFlightCall:
    __slots__ = ("event", "result", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Any = _SF_UNSET
        self.error: BaseException | None = None


class _SingleFlight:
    """v2.21 R2-136 ④ / P1-R8 (m-10): 同 key 并发去重（哨兵区分 None；超时不再放任全员并发惊群）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inflight: dict[tuple[Any, ...], _InFlightCall] = {}

    def do(self, key: tuple[Any, ...], fn: Callable[[], Any], *, wait_timeout: float = 30.0) -> tuple[Any, bool]:
        """返回 (result, shared)：shared=True 表示复用了同飞请求的结果，未重复打上游。"""
        with self._lock:
            existing = self._inflight.get(key)
            if existing is None:
                call = _InFlightCall()
                self._inflight[key] = call
                is_leader = True
            else:
                call = existing
                is_leader = False

        if not is_leader:
            signaled = call.event.wait(timeout=max(0.01, float(wait_timeout)))
            if signaled:
                if call.error is not None:
                    raise call.error
                if call.result is not _SF_UNSET:
                    return call.result, True
            # P1-R8 (m-10) / P2-0.4: leader 超时未返回时禁止跟随者惊群，抛结构化 Dl2Error(504) 防未捕获 HTTP 500
            raise Dl2Error(
                "DL2_UPSTREAM_TIMEOUT",
                "同路径并发解析等待超时，请稍后重试",
                http_status=504,
            )

        try:
            call.result = fn()
            return call.result, False
        except BaseException as exc:
            call.error = exc
            raise
        finally:
            with self._lock:
                if self._inflight.get(key) is call:
                    self._inflight.pop(key, None)
            call.event.set()


class _Dl2StatsCollector:
    """进程内实时统计计数器（重启清零，绝不落库；v2.21 增加 by_stage 分段耗时与 warm_hit_ratio）。"""

    def __init__(self, max_samples: int = 200):
        self._lock = threading.Lock()
        self._hits = 0
        self._misses = 0
        self._prewarm_hits = 0
        self._prewarm_populated = 0
        self._resolve_count = 0
        self._errors_by_code: dict[str, int] = {}
        self._by_drive: dict[str, dict[str, int]] = {}
        self._latencies_ms: deque[float] = deque(maxlen=max_samples)
        self._resolve_ms_samples: deque[float] = deque(maxlen=max_samples)
        self._hop_ms_samples: deque[float] = deque(maxlen=max_samples)
        self._cold_miss_samples: deque[dict[str, Any]] = deque(maxlen=20)
        self._recent_errors: deque[dict[str, Any]] = deque(maxlen=20)
        self._failover_switches = 0
        self._auth_alerts_sent = 0
        self._quark_link_method: dict[str, int] = {"tv": 0, "web": 0, "other": 0}
        self._quark_transport: dict[str, int] = {"302": 0, "proxy": 0}
        self._quark_window_bytes = 0
        self._quark_fallback_total = 0

    def record_success(
        self,
        *,
        drive: str,
        cache_hit: bool,
        elapsed_ms: float,
        cache_state: str | None = None,
        count_prewarm_hit: bool = True,
    ) -> None:
        sample = round(max(0.01, float(elapsed_ms)), 2)
        state = cache_state or ("hit" if cache_hit else "miss")
        with self._lock:
            if state in ("hit", "prewarm"):
                self._hits += 1
                if state == "prewarm" and count_prewarm_hit:
                    self._prewarm_hits += 1
            else:
                self._misses += 1
            bucket = self._by_drive.setdefault(drive, {"hits": 0, "misses": 0, "errors": 0})
            if state in ("hit", "prewarm"):
                bucket["hits"] += 1
            else:
                bucket["misses"] += 1
            self._latencies_ms.append(sample)

    def record_resolve(self, *, resolve_ms: float, hop_ms: float) -> None:
        with self._lock:
            self._resolve_count += 1
            self._resolve_ms_samples.append(round(max(0.01, float(resolve_ms)), 2))
            self._hop_ms_samples.append(round(max(0.0, float(hop_ms)), 2))

    def record_cold_miss(self, *, path: str, resolve_ms: float, hop_ms: float) -> None:
        """F-146: 环形保留最近 20 条冷未命中样本，用于区分冷启动与热命中分布。"""
        from datetime import datetime, timezone

        sample = {
            "path": str(path or "").strip(),
            "resolve_ms": round(max(0.0, float(resolve_ms)), 2),
            "hop_ms": round(max(0.0, float(hop_ms)), 2),
            "at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        with self._lock:
            self._cold_miss_samples.append(sample)

    def record_prewarm_populated(self, count: int = 1) -> None:
        with self._lock:
            self._prewarm_populated += max(0, int(count))

    def record_failover(self) -> None:
        with self._lock:
            self._failover_switches += 1

    def record_auth_alert(self) -> None:
        with self._lock:
            self._auth_alerts_sent += 1

    def record_quark_playback(
        self,
        *,
        api_source: str = "",
        transport: str = "",
        fallback: bool = False,
    ) -> None:
        src = str(api_source or "").strip().lower()
        method_key = "tv" if src == "tv" else ("web" if src == "web" else "other")
        t_raw = str(transport or "").strip().lower()
        t_key = "proxy" if t_raw == "proxy" else "302"
        with self._lock:
            self._quark_link_method[method_key] = int(self._quark_link_method.get(method_key, 0)) + 1
            self._quark_transport[t_key] = int(self._quark_transport.get(t_key, 0)) + 1
            if fallback:
                self._quark_fallback_total += 1

    def record_quark_window_bytes(self, nbytes: int) -> None:
        if nbytes <= 0:
            return
        with self._lock:
            self._quark_window_bytes += int(nbytes)

    def record_error(
        self,
        *,
        drive: str,
        code: str,
        elapsed_ms: float,
        http_status: int | None = None,
        detail: str = "",
    ) -> None:
        from datetime import datetime, timezone

        _ = elapsed_ms
        clean_detail = re.sub(
            r"(?i)(token|cookie|password|secret|authorization|access_token|refresh_token)=[^&\s;]+",
            r"\1=***",
            str(detail or "").strip(),
        )[:160]
        entry = {
            "at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "drive": str(drive or "").strip(),
            "code": str(code or "ERROR").strip(),
            "http_status": int(http_status) if http_status is not None else None,
            "detail": clean_detail,
        }
        with self._lock:
            self._errors_by_code[code] = int(self._errors_by_code.get(code, 0)) + 1
            if drive:
                bucket = self._by_drive.setdefault(drive, {"hits": 0, "misses": 0, "errors": 0})
                bucket["errors"] += 1
            self._recent_errors.append(entry)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            samples = sorted(self._latencies_ms)
            resolve_samples = sorted(self._resolve_ms_samples)
            hop_samples = sorted(self._hop_ms_samples)
            hits = self._hits
            misses = self._misses
            prewarm_hits = self._prewarm_hits
            prewarm_populated = self._prewarm_populated
            resolve_count = self._resolve_count
            errors_by_code = dict(self._errors_by_code)
            by_drive = {k: dict(v) for k, v in self._by_drive.items()}
            cold_miss_samples = list(self._cold_miss_samples)
            recent_errors = list(self._recent_errors)
            failover_switches = self._failover_switches
            auth_alerts_sent = self._auth_alerts_sent
            quark_metrics = {
                "link_method": dict(self._quark_link_method),
                "transport": dict(self._quark_transport),
                "window_bytes": int(self._quark_window_bytes),
                "fallback_total": int(self._quark_fallback_total),
            }

        def _pct(vals: list[float], p: float) -> float | None:
            if not vals:
                return None
            if len(vals) < 2:
                return round(vals[0], 2)
            idx = min(len(vals) - 1, max(0, int(round((len(vals) - 1) * p))))
            return round(vals[idx], 2)

        first_play_total = prewarm_hits + misses
        warm_hit_ratio = round(prewarm_hits / first_play_total, 4) if first_play_total > 0 else 0.0
        total_lookups = hits + misses
        hit_rate = round(hits / total_lookups, 4) if total_lookups > 0 else 0.0
        errors_total = sum(int(v or 0) for v in errors_by_code.values())
        from app.services import dl2_redirect as _dl2

        proxy_cache_snap = _dl2._get_proxy_cache_snapshot()

        return {
            "enabled": is_dl2_enabled(),
            "cache_ttl": get_dl2_cache_ttl(),
            "cache_size": dl2_link_cache.size(),
            "negative_cache": dl2_negative_cache.snapshot(),
            "supported_drives": sorted(DL2_SUPPORTED.keys()),
            "drive_specs": [
                {
                    "drive": spec.drive_key,
                    "drive_type": spec.drive_type,
                    "label": spec.label,
                    "mode": spec.mode,
                    "ua_bound": spec.ua_bound,
                    "follow_cdn_hop": spec.follow_cdn_hop,
                    "default_ttl": spec.default_ttl,
                    "note": spec.note,
                }
                for spec in DL2_DRIVE_SPECS.values()
            ],
            "proxy_cache": proxy_cache_snap,
            "parallel_windows": int(proxy_cache_snap.get("parallel_windows") or 0),
            "prefetch_bytes": int(proxy_cache_snap.get("prefetch_bytes") or 0),
            "non_redirectable": sorted(DL2_NON_REDIRECTABLE.keys()),
            "hits": hits,
            "misses": misses,
            "hit_rate": hit_rate,
            "prewarm_hits": prewarm_hits,
            "prewarm_populated": prewarm_populated,
            "resolve_count": resolve_count,
            "warm_hit_ratio": warm_hit_ratio,
            "errors_total": errors_total,
            "errors_by_code": errors_by_code,
            "recent_errors": recent_errors,
            "by_drive": by_drive,
            "failover_switches": failover_switches,
            "auth_alerts_sent": auth_alerts_sent,
            "quark_metrics": quark_metrics,
            "sample_count": len(samples),
            "p50_ms": _pct(samples, 0.50),
            "p95_ms": _pct(samples, 0.95),
            "by_stage": {
                "resolve_p50_ms": _pct(resolve_samples, 0.50),
                "resolve_p95_ms": _pct(resolve_samples, 0.95),
                "hop_p50_ms": _pct(hop_samples, 0.50),
                "hop_p95_ms": _pct(hop_samples, 0.95),
            },
            "cold_miss_samples": cold_miss_samples,
        }

    def reset(self) -> None:
        with self._lock:
            self._hits = 0
            self._misses = 0
            self._prewarm_hits = 0
            self._prewarm_populated = 0
            self._resolve_count = 0
            self._failover_switches = 0
            self._auth_alerts_sent = 0
            self._errors_by_code.clear()
            self._by_drive.clear()
            self._latencies_ms.clear()
            self._resolve_ms_samples.clear()
            self._hop_ms_samples.clear()
            self._cold_miss_samples.clear()
            self._recent_errors.clear()
        dl2_negative_cache.reset_stats()


dl2_link_cache = _MemoryTTLCache(maxsize=8192)
dl2_negative_cache = _NegativeTTLCache(maxsize=2048, ttl_seconds=20.0)
dl2_link_cache._on_clear = dl2_negative_cache.clear  # type: ignore[attr-defined]
dl2_link_cache._on_evict_path = dl2_negative_cache.evict_account_path  # type: ignore[attr-defined]
dl2_link_cache._on_evict_account = dl2_negative_cache.evict_account  # type: ignore[attr-defined]
dl2_adapter_cache = _AdapterTTLCache(maxsize=256, ttl_seconds=900.0)
dl2_single_flight = _SingleFlight()
dl2_stats = _Dl2StatsCollector(max_samples=200)


def is_dl2_enabled() -> bool:
    env_val = os.getenv("DL2_ENABLED")
    if env_val is not None:
        return env_val.strip().lower() not in {"0", "false", "no", "off", ""}
    return bool(getattr(settings, "dl2_enabled", True))


def get_dl2_cache_ttl() -> int:
    env_val = os.getenv("DL2_CACHE_TTL")
    if env_val is not None and env_val.strip().isdigit():
        return max(1, int(env_val.strip()))
    return max(1, int(getattr(settings, "dl2_cache_ttl", 1800) or 1800))


def is_dl2_prewarm_enabled() -> bool:
    env_val = os.getenv("DL2_PREWARM_ENABLED")
    if env_val is not None:
        return env_val.strip().lower() not in {"0", "false", "no", "off", ""}
    return bool(getattr(settings, "dl2_prewarm_enabled", True))


def get_dl2_prewarm_limit() -> int:
    env_val = os.getenv("DL2_PREWARM_LIMIT")
    if env_val is not None and env_val.strip().isdigit():
        return max(1, int(env_val.strip()))
    return max(1, int(getattr(settings, "dl2_prewarm_limit", 50) or 50))


def normalize_dl2_path(raw_path: str, *, decode: bool = True) -> str:
    """P2-2 (M-18): 规范化路径（decode=True 时执行一次 unquote，已解码入口传 decode=False 防双重解码），去掉前导 /，禁止 .. 段。"""
    text = str(raw_path or "")
    decoded = unquote(text) if decode else text
    decoded = decoded.replace("\\", "/")
    parts = [seg for seg in decoded.split("/") if seg != ""]
    if not parts:
        raise Dl2InvalidPathError("文件路径不能为空")
    for seg in parts:
        if seg in (".", ".."):
            raise Dl2InvalidPathError("路径包含非法段（禁止 . 或 ..）")
    return "/".join(parts)



_QUARK_BOUNDED_REDIRECT_MAX_BYTES = 64 * 1024 * 1024  # 64 MiB：夸克 CDN 实测 <=64MB 有界 Range 高速，无界 bytes=N- 限速 ~100KB/s
_SINGLE_BYTE_RANGE_RE = re.compile(r"^bytes=(\d+)-(\d*)$", re.IGNORECASE)


def resolve_effective_quark_quality(
    drive_key: str,
    playback_opts: dict[str, Any],
    *,
    client_ip: str | None = None,
    explicit_quality: str | None = None,
    force_wan: bool = False,
) -> str:
    """统一推导夸克画质/转码模式参数，供 `/dl2/` 路由与 8097 透明反代共用（零漂移）。"""
    raw_q = str(explicit_quality or "").strip().lower()
    if raw_q in {"original", "raw", "source"}:
        return ""
    if raw_q:
        return raw_q
    if str(drive_key or "").strip().lower() not in ("quark", "auto"):
        return ""
    quark_play_mode = str(playback_opts.get("quark_play_mode") or "").strip().lower()
    if quark_play_mode not in {"all_streaming", "wan_streaming", "download"}:
        quark_play_mode = "wan_streaming" if bool(playback_opts.get("quark_wan_streaming_enabled")) else "download"
    from app.services.dl2_redirect_parts.router import is_ip_intranet

    in_intranet = False if force_wan else is_ip_intranet(client_ip, playback_opts.get("intranet_cidrs"))
    if quark_play_mode == "all_streaming":
        if in_intranet:
            return str(playback_opts.get("quark_lan_default_quality") or "4k").strip().lower()
        return str(playback_opts.get("quark_wan_default_quality") or "super").strip().lower()
    if quark_play_mode == "wan_streaming":
        if not in_intranet:
            return str(playback_opts.get("quark_wan_default_quality") or "super").strip().lower()
        return ""
    return ""


def is_streaming_direct_link(link: Any) -> bool:
    """判断直链是否为转码流（.m3u8 或夸克 TV 4K MP4 `tv_streaming`）。"""
    url_low = str(getattr(link, "url", "") or "").lower()
    api_src = str(getattr(link, "api_source", "") or "").strip().lower()
    return (".m3u8" in url_low) or (api_src == "tv_streaming")


def should_force_quark_windowed_proxy(
    range_header: str | None,
    *,
    is_head: bool,
    transport_mode: str = "auto",
    is_m3u8: bool = False,
) -> tuple[bool, str]:
    """根据客户端 Range 形态与 QuarkIntranetTransport 策略决定夸克是否强制走 8MiB 窗口反代。

    - `HEAD` 与 `.m3u8` 转码流不走窗口反代；
    - `redirect`：强制尊重 307 重定向；
    - `proxy`：始终走 8MiB 窗口反代；
    - `auto`（默认）：仅对有界且 <= 64 MiB 的小 Range 走 307 重定向；
      无 Range、无界 `bytes=N-` 或超大 Range（> 64 MiB）一律强制走 8MiB 窗口反代，避免夸克对无界长连接限速 ~100KB/s。
    """
    if is_head or is_m3u8:
        return False, ""
    mode = str(transport_mode or "auto").strip().lower()
    if mode == "redirect":
        return False, ""
    if mode == "proxy":
        return True, "quark-forced-proxy"
    raw_range = str(range_header or "").strip()
    if not raw_range:
        return True, "quark-unbounded-range-proxy"
    m = _SINGLE_BYTE_RANGE_RE.match(raw_range)
    if not m:
        return True, "quark-unbounded-range-proxy"
    start_str, end_str = m.group(1), m.group(2)
    if not end_str:
        return True, "quark-unbounded-range-proxy"
    start_b = int(start_str)
    end_b = int(end_str)
    if end_b < start_b:
        return True, "quark-unbounded-range-proxy"
    if (end_b - start_b + 1) > _QUARK_BOUNDED_REDIRECT_MAX_BYTES:
        return True, "quark-large-range-proxy"
    return False, ""


_ANCHOR_PARAM_RE = re.compile(r"^[A-Za-z0-9._:@~-]{1,128}$")
_ANCHOR_SIG_RE = re.compile(r"^[0-9a-f]{16,64}$")


def sanitize_dl2_anchor_param(raw: str | None) -> str | None:
    text = str(raw or "").strip()
    if not text or not _ANCHOR_PARAM_RE.match(text):
        return None
    return text


def resolve_dl2_drive_key(drive_type_or_key: str) -> str:
    raw = str(drive_type_or_key or "").strip().lower()
    if raw in DL2_DRIVE_SPECS:
        return raw
    return str(DL2_DRIVE_TYPE_TO_KEY.get(raw) or raw)


def _get_dl2_anchor_hmac_key(url_token: str | None = None) -> bytes:
    """v2.50.0 (B-01): 派生锚点 HMAC-SHA256 签名密钥（优先绑定 dl2_url_token，为空时派生自本机持久化服务端密钥）。"""
    tok = str(url_token or "").strip()
    server_secret = (
        str(getattr(settings, "jwt_secret_key", "") or "").strip()
        or str(getattr(settings, "internal_runtime_notify_token", "") or "").strip()
        or str(getattr(settings, "credential_encryption_key", "") or "").strip()
        or "cloudautostrm-fallback-anchor-key"
    )
    material = f"dl2-anchor-v1|{tok}|{server_secret}".encode("utf-8")
    return hashlib.sha256(material).digest()


def sign_dl2_anchor(
    *,
    drive_key: str,
    clean_path: str,
    fid: str,
    pick_code: str = "",
    account_id: int = 0,
    file_size: int = 0,
    url_token: str | None = None,
) -> str:
    """v2.50.0 (B-01/B-02/M-03/M-04): 对 (drive, path, aid, fid, pc, sz) 生成 20-hex 截断 HMAC-SHA256 签名。"""
    dkey = resolve_dl2_drive_key(drive_key)
    norm_p = normalize_dl2_path(clean_path, decode=False)
    fid_s = str(fid or "").strip()
    pc_s = str(pick_code or "").strip() if dkey == "115" else ""
    aid_i = max(0, int(account_id or 0))
    sz_i = max(0, int(file_size or 0))
    payload = f"v1|{dkey}|{norm_p}|{aid_i}|{fid_s}|{pc_s}|{sz_i}".encode("utf-8")
    key = _get_dl2_anchor_hmac_key(url_token)
    return hmac.new(key, payload, hashlib.sha256).hexdigest()[:20]


def verify_dl2_anchor(
    *,
    drive_key: str,
    clean_path: str,
    fid: str | None,
    pick_code: str | None = None,
    account_id: int | None = None,
    file_size: int | None = None,
    sig: str | None = None,
    url_token: str | None = None,
) -> tuple[str | None, str, int | None, int, bool]:
    """v2.50.0 (B-01): 严格校验 URL 锚点 HMAC 签名；未签名或任何字段被篡改均静默丢弃并回退 DB 路径查表。

    返回 (verified_fid, verified_pick_code, verified_account_id, verified_size, verified_ok)。
    """
    fid_clean = sanitize_dl2_anchor_param(fid)
    sig_clean = str(sig or "").strip().lower()
    if not fid_clean or not sig_clean or not _ANCHOR_SIG_RE.match(sig_clean):
        return None, "", None, 0, False
    dkey = resolve_dl2_drive_key(drive_key)
    pc_clean = sanitize_dl2_anchor_param(pick_code) or "" if dkey == "115" else ""
    try:
        aid_i = max(0, int(account_id or 0))
    except (TypeError, ValueError):
        return None, "", None, 0, False
    try:
        sz_i = max(0, int(file_size or 0))
    except (TypeError, ValueError):
        return None, "", None, 0, False
    expected = sign_dl2_anchor(
        drive_key=dkey,
        clean_path=clean_path,
        fid=fid_clean,
        pick_code=pc_clean,
        account_id=aid_i,
        file_size=sz_i,
        url_token=url_token,
    )
    if not hmac.compare_digest(sig_clean, expected):
        return None, "", None, 0, False
    return fid_clean, pc_clean, (aid_i if aid_i > 0 else None), sz_i, True
