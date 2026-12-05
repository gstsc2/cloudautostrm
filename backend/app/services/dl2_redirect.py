"""v2.30.0 自研多网盘真 302 通道 `/dl2/{drive}/{path}` 核心直链解析、连接复用、长缓存、Single-Flight 与异步预热。

支持驱动（逐步替代上游内置 Go dl302）：
- 真 302 驱动：`189`（天翼云盘）、`115`（115 网盘，自动按播放器 UA 分桶防 403）、`139`（中国移动云盘）、`123`（123 云盘）、`aliyun`（阿里云盘）；
- `quark` CDN 直链绑定登录会话无法纯 302 重定向，直接返回 501 `DL2_DRIVE_NOT_REDIRECTABLE`（指引回 `/dl/quark/`）；
- 其余未实现驱动返回 501 `DL2_DRIVE_UNSUPPORTED`；
- 绝不新增数据库表、绝不落盘缓存，仅使用进程内有界 TTL 缓存（默认 1800s，maxsize=4096）与内存计数器；
- 严禁将网盘 cookie 拼接进重定向 Location，严禁在错误 detail 中泄露上游 URL；
- 不动 `/dl/` 兼容路径，`DL2_ENABLED=0` 立即 503 下线。
"""

from __future__ import annotations

from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import logging
import mimetypes
import os
import re
import threading
import time
from typing import Any, Callable, Iterable
from urllib.parse import parse_qs, unquote, urlsplit

import requests
from requests.adapters import HTTPAdapter
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.settings import settings
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.dl302_settings import extract_dl302_cache_base_paths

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

_URL_SCRUB_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_STRM_DL_RE = re.compile(r"/dl2?/([^/]+)/([^?#]+)")
_NOT_FOUND_KEYWORDS = ("不存在", "目录", "路径段是文件")
_AUTH_EVICT_KEYWORDS = ("401", "403", "412", "invalidsessionkey", "session", "unauthorized", "token", "login", "登录", "鉴权", "失效")

# v2.21 R2-136 ①：模块级连接复用 Session，消除二跳 CDN 探测的 TCP+TLS 握手成本（~150-200ms）
_HOP_SESSION = requests.Session()
_HOP_HTTP_ADAPTER = HTTPAdapter(pool_connections=8, pool_maxsize=16, max_retries=0)
_HOP_SESSION.mount("http://", _HOP_HTTP_ADAPTER)
_HOP_SESSION.mount("https://", _HOP_HTTP_ADAPTER)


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
        scrubbed = _URL_SCRUB_RE.sub("[redacted-url]", str(raw_message or "上游换链失败").strip())
        safe_detail = scrubbed[:200] if scrubbed else "上游换链失败"
        super().__init__("DL2_UPSTREAM_FAILED", "上游换链失败", http_status=502, detail=safe_detail)


class Dl2QuarkStreamingUnavailableError(Dl2Error):
    def __init__(self, raw_message: str = "夸克转码直链暂不可用") -> None:
        scrubbed = _URL_SCRUB_RE.sub("[redacted-url]", str(raw_message or "夸克转码直链暂不可用").strip())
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

    for key in ("expires", "expire", "x-oss-expires"):
        raw = ci_qs.get(key)
        if raw and raw.isdigit():
            val = float(int(raw))
            if 1_700_000_000.0 <= val <= 4_102_444_800.0:
                candidates.append(val)

    return min(candidates) if candidates else None


def _compute_link_expires_at(url: str, ttl_seconds: float, *, now_ts: float | None = None) -> float:
    now = float(now_ts) if now_ts is not None else time.time()
    ttl_exp = now + max(5.0, float(ttl_seconds or 600.0))
    url_exp = _parse_url_expiry(url)
    if url_exp is not None and url_exp > now + 5.0:
        return min(ttl_exp, url_exp)
    return ttl_exp


def probe_redirect_head_meta(
    url: str,
    *,
    cached_size: int = 0,
    clean_path: str = "",
    user_agent: str = "",
) -> tuple[int | None, str]:
    """D-3: 真 302 驱动收到 HEAD 时在服务端给出 Content-Length / Content-Type，避免客户端跟随 307 触发 S3 GET-only 403。"""
    content_type = guess_media_content_type(clean_path)
    if int(cached_size or 0) > 0:
        return int(cached_size), content_type
    headers: dict[str, str] = {"Range": "bytes=0-0"}
    if user_agent:
        headers["User-Agent"] = user_agent
    resp = None
    try:
        resp = _HOP_SESSION.get(url, headers=headers, allow_redirects=True, stream=True, timeout=(3.0, 5.0))
        ct = str(resp.headers.get("Content-Type") or "").split(";", 1)[0].strip()
        if ct and ct != "application/octet-stream":
            content_type = ct
        cr = str(resp.headers.get("Content-Range") or "").strip()
        m = _CONTENT_RANGE_TOTAL_RE.search(cr)
        if m:
            total = int(m.group(1))
            if total > 0:
                return total, content_type
        if resp.status_code == 200:
            cl = str(resp.headers.get("Content-Length") or "").strip()
            if cl.isdigit() and int(cl) > 0:
                return int(cl), content_type
    except Exception as exc:
        logger.debug("dl2 head fallback range probe failed: %s", _format_exc(exc))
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
        return removed

    def clear(self) -> None:
        with self._lock:
            self._store.clear()

    def size(self) -> int:
        now = time.monotonic()
        with self._lock:
            expired = [k for k, v in self._store.items() if now >= v[0]]
            for k in expired:
                self._store.pop(k, None)
            return len(self._store)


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
            _discard_adapter_init_lock(old_key)

    def pop(self, account_id: int) -> None:
        aid = int(account_id)
        with self._lock:
            self._store.pop(aid, None)
        _discard_adapter_init_lock(aid)

    def clear(self) -> None:
        with self._lock:
            keys = list(self._store.keys())
            self._store.clear()
        for aid in keys:
            _discard_adapter_init_lock(int(aid))

    def size(self) -> int:
        now = time.monotonic()
        with self._lock:
            expired = [k for k, (exp, _) in self._store.items() if now >= exp]
            for k in expired:
                self._store.pop(k, None)
            return len(self._store)


class _InFlightCall:
    __slots__ = ("event", "result", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Any = None
        self.error: BaseException | None = None


class _SingleFlight:
    """v2.21 R2-136 ④：同 key 并发去重（同一文件并发 N 路仅触发 1 次上游解析）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inflight: dict[tuple[Any, ...], _InFlightCall] = {}

    def do(self, key: tuple[Any, ...], fn: Callable[[], Any]) -> tuple[Any, bool]:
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
            call.event.wait(timeout=30.0)
            if call.error is not None:
                raise call.error
            if call.result is not None:
                return call.result, True
            # 若 leader 超时未返回，则降级直接执行
            return fn(), False

        try:
            call.result = fn()
            return call.result, False
        except BaseException as exc:
            call.error = exc
            raise
        finally:
            with self._lock:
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

    def record_error(self, *, drive: str, code: str, elapsed_ms: float) -> None:
        _ = elapsed_ms
        with self._lock:
            self._errors_by_code[code] = int(self._errors_by_code.get(code, 0)) + 1
            if drive:
                bucket = self._by_drive.setdefault(drive, {"hits": 0, "misses": 0, "errors": 0})
                bucket["errors"] += 1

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
        proxy_cache_snap = _get_proxy_cache_snapshot()

        return {
            "enabled": is_dl2_enabled(),
            "cache_ttl": get_dl2_cache_ttl(),
            "cache_size": dl2_link_cache.size(),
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
            "prewarm_hits": prewarm_hits,
            "prewarm_populated": prewarm_populated,
            "resolve_count": resolve_count,
            "warm_hit_ratio": warm_hit_ratio,
            "errors_by_code": errors_by_code,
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


dl2_link_cache = _MemoryTTLCache(maxsize=4096)
dl2_adapter_cache = _AdapterTTLCache(maxsize=8, ttl_seconds=300.0)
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


def normalize_dl2_path(raw_path: str) -> str:
    """对路径执行一次 unquote，去掉前导 /，禁止任何 .. 路径穿越段。"""
    decoded = unquote(str(raw_path or ""))
    decoded = decoded.replace("\\", "/")
    parts = [seg for seg in decoded.split("/") if seg != ""]
    if not parts:
        raise Dl2InvalidPathError("文件路径不能为空")
    for seg in parts:
        if seg in (".", ".."):
            raise Dl2InvalidPathError("路径包含非法段（禁止 . 或 ..）")
    return "/".join(parts)


def _select_accounts(db: Session, drive_type: str) -> list[DriveAccount]:
    """返回指定网盘类型所有已启用账号（active 优先，其次按 is_default / priority / id 排序，供故障切换）。"""
    rows = list(
        db.execute(
            select(DriveAccount)
            .where(DriveAccount.drive_type == drive_type, DriveAccount.enabled.is_(True))
            .order_by(DriveAccount.is_default.desc(), DriveAccount.priority.asc(), DriveAccount.id.asc())
        )
        .scalars()
        .all()
    )
    if not rows:
        return []
    active = [r for r in rows if str(getattr(r, "runtime_status", "") or "").lower() == "active"]
    rest = [r for r in rows if r not in active]
    return active + rest


def _select_account(db: Session, drive_type: str) -> DriveAccount | None:
    accounts = _select_accounts(db, drive_type)
    return accounts[0] if accounts else None


# ---------------------------------------------------------------- v2.38.1: 播放侧多号权重负载均衡 + 智能最优选路 + 缓存精准路由

_DL2_ROUTE_POLICY_LOCK = threading.Lock()
_DL2_ROUTE_POLICY_CACHE: tuple[float, str, bool] = (0.0, "priority", True)

_VIP_LIMIT_TOKENS: tuple[str, ...] = (
    "filetoolarge",
    "非会员",
    "开通会员",
    "超级会员",
    "会员限制",
    "code=254",
    "code\":254",
    "size limit",
    "oversize",
    "限速",
)
_RATE_OR_AUTH_COOLDOWN_TOKENS: tuple[str, ...] = (
    "401",
    "403",
    "429",
    "unauthorized",
    "forbidden",
    "too many requests",
    "rate limit",
    "风控",
    "频控",
    "限流",
    "cookie失效",
    "登录失效",
    "重新登录",
)


_DL2_PLAYBACK_OPTS_CACHE: tuple[float, dict[str, Any]] = (0.0, {})


def invalidate_dl2_routing_policy_cache() -> None:
    global _DL2_ROUTE_POLICY_CACHE, _DL2_PLAYBACK_OPTS_CACHE
    with _DL2_ROUTE_POLICY_LOCK:
        _DL2_ROUTE_POLICY_CACHE = (0.0, "priority", True)
        _DL2_PLAYBACK_OPTS_CACHE = (0.0, {})


def get_dl2_playback_options(db: Session | None) -> dict[str, Any]:
    """读取夸克取链模式、外网多码率转码开关、内网网段与 /dl/ 可选 Token（3s 轻量缓存）。"""
    global _DL2_PLAYBACK_OPTS_CACHE
    now = time.monotonic()
    stale_cached: dict[str, Any] = {}
    with _DL2_ROUTE_POLICY_LOCK:
        exp, cached = _DL2_PLAYBACK_OPTS_CACHE
        if now < exp and cached:
            return dict(cached)
        if cached:
            stale_cached = dict(cached)

    opts: dict[str, Any] = {
        "quark_download_api": "auto",
        "quark_intranet_transport": "auto",
        "quark_play_mode": "download",
        "quark_wan_streaming_enabled": False,
        "quark_lan_default_quality": "4k",
        "quark_wan_default_quality": "super",
        "quark_streaming_fallback": "fallback_raw",
        "dl2_url_token": "",
        "token_state": "empty",
        "intranet_cidrs": [],
    }
    loaded_ok = db is None
    if db is not None:
        try:
            from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config

            cfg = load_dl302_config(get_or_create_dl302_setting(db))
            opts["quark_download_api"] = str(cfg.get("quark_download_api") or "auto").strip().lower()
            opts["quark_intranet_transport"] = str(cfg.get("quark_intranet_transport") or "auto").strip().lower()
            opts["quark_play_mode"] = str(cfg.get("quark_play_mode") or "download").strip().lower()
            opts["quark_wan_streaming_enabled"] = bool(cfg.get("quark_wan_streaming_enabled", False))
            opts["quark_lan_default_quality"] = str(cfg.get("quark_lan_default_quality") or "4k").strip().lower()
            opts["quark_wan_default_quality"] = str(cfg.get("quark_wan_default_quality") or "super").strip().lower()
            opts["quark_streaming_fallback"] = str(cfg.get("quark_streaming_fallback") or "fallback_raw").strip().lower()
            opts["dl2_url_token"] = str(cfg.get("dl2_url_token") or "").strip()
            opts["token_state"] = "configured" if opts["dl2_url_token"] else "empty"
            opts["intranet_cidrs"] = list(cfg.get("intranet_cidrs") or [])
            loaded_ok = True
        except Exception as exc:
            logger.warning("dl2 load playback options failed, preserving previous cache to avoid fail-open: %s", exc)
            if stale_cached:
                return stale_cached
            opts["token_state"] = "unknown"
            return opts

    if loaded_ok:
        with _DL2_ROUTE_POLICY_LOCK:
            _DL2_PLAYBACK_OPTS_CACHE = (now + 3.0, dict(opts))
    return opts


def is_ip_intranet(ip_str: str | None, cidrs: list[str] | tuple[str, ...] | None) -> bool:
    """判断客户端 IP 是否属于配置的局域网 CIDR（支持解包双栈 IPv4-mapped IPv6，无合法 IP 时默认按内网放行）。"""
    import ipaddress

    raw = str(ip_str or "").strip()
    if not raw or raw in {"testclient", "localhost"}:
        return True
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    cidr_list = list(cidrs or [])
    if not cidr_list:
        return bool(addr.is_private or addr.is_loopback or addr.is_link_local)
    for item in cidr_list:
        try:
            if addr in ipaddress.ip_network(str(item).strip(), strict=False):
                return True
        except ValueError as exc:
            logger.debug("ignore invalid intranet cidr=%r err=%s", item, exc)
            continue
    return False


def get_dl2_routing_policy(db: Session | None) -> tuple[str, bool]:
    """读取 302 播放选路策略 (priority/weighted_rr/smart) 与缓存命中优先开关（3s 轻量缓存）。"""
    global _DL2_ROUTE_POLICY_CACHE
    now = time.monotonic()
    with _DL2_ROUTE_POLICY_LOCK:
        exp, cached_strategy, cached_prefer = _DL2_ROUTE_POLICY_CACHE
        if now < exp:
            return cached_strategy, cached_prefer

    strategy = "priority"
    prefer_cached = True
    if db is not None:
        try:
            from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config

            cfg = load_dl302_config(get_or_create_dl302_setting(db))
            raw_s = str(cfg.get("dl2_route_strategy") or "priority").strip().lower()
            if raw_s in ("priority", "weighted_rr", "smart"):
                strategy = raw_s
            prefer_cached = bool(cfg.get("dl2_prefer_cached_account", True))
        except Exception as exc:
            logger.debug("dl2 load routing policy failed, fallback priority: %s", exc)

    with _DL2_ROUTE_POLICY_LOCK:
        _DL2_ROUTE_POLICY_CACHE = (now + 3.0, strategy, prefer_cached)
    return strategy, prefer_cached


def get_account_dl2_weight(account: DriveAccount) -> int:
    """从 DriveAccount.config_json 读取播放分流权重（0~100，默认 100；0 表示仅作故障备胎）。"""
    try:
        cfg = AdapterRegistry.parse_config_json(
            str(getattr(account, "drive_type", "") or ""),
            getattr(account, "config_json", None),
            getattr(account, "cookie", None),
        )
        raw = cfg.get("dl2_weight") if isinstance(cfg, dict) else None
        if raw in (None, ""):
            return 100
        return max(0, min(100, int(raw)))
    except Exception as exc:
        logger.debug("dl2 parse account dl2_weight failed id=%s: %s", getattr(account, "id", None), exc)
        return 100


@dataclass
class _AccountRouteState:
    account_id: int
    account_name: str = ""
    drive_key: str = ""
    configured_weight: int = 100
    resolve_ms_window: deque[float] = field(default_factory=lambda: deque(maxlen=20))
    outcomes: deque[bool] = field(default_factory=lambda: deque(maxlen=20))
    ewma_resolve_ms: float = 0.0
    success_count: int = 0
    error_count: int = 0
    selected_count: int = 0
    failover_in_count: int = 0
    consecutive_errors: int = 0
    cooldown_until: float = 0.0
    vip_limited_until: float = 0.0
    last_error: str | None = None
    last_selected_at: float = 0.0
    last_cooldown_log_at: float = 0.0


class _Dl2AccountRouter:
    """v2.38.1: 播放侧多账号平滑加权轮询（SWRR）与智能最优健康选路路由器。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._states: dict[int, _AccountRouteState] = {}
        # (drive_key, pool_signature) -> {account_id: current_weight}
        self._swrr: dict[tuple[str, tuple[int, ...]], dict[int, float]] = {}

    def reset(self) -> None:
        with self._lock:
            self._states.clear()
            self._swrr.clear()

    def is_in_cooldown(self, account_id: int) -> bool:
        now = time.monotonic()
        with self._lock:
            st = self._states.get(int(account_id))
            return bool(st is not None and st.cooldown_until > now)

    def _get_or_create_unlocked(self, account_id: int, account_name: str = "", drive_key: str = "", weight: int = 100) -> _AccountRouteState:
        st = self._states.get(account_id)
        if st is None:
            st = _AccountRouteState(
                account_id=account_id,
                account_name=account_name,
                drive_key=drive_key,
                configured_weight=weight,
            )
            self._states[account_id] = st
        else:
            if account_name:
                st.account_name = account_name
            if drive_key:
                st.drive_key = drive_key
            st.configured_weight = weight
        return st

    def _error_rate_unlocked(self, st: _AccountRouteState) -> float:
        if not st.outcomes:
            return 0.0
        fails = sum(1 for ok in st.outcomes if not ok)
        return round(fails / len(st.outcomes), 4)

    def _health_score_unlocked(self, st: _AccountRouteState, now: float, *, file_size_hint: int = 0) -> float:
        if st.cooldown_until > now:
            return 5.0
        err_rate = self._error_rate_unlocked(st)
        score = 100.0 * max(0.15, 1.0 - err_rate * 0.85)
        if st.ewma_resolve_ms > 0:
            # 300ms 基准：越快越靠近 100，>1500ms 逐步降权
            lat_factor = min(1.15, max(0.35, 350.0 / max(st.ewma_resolve_ms, 100.0)))
            score *= min(1.0, lat_factor)
        if file_size_hint >= 500 * 1024 * 1024 and st.vip_limited_until > now:
            score *= 0.1
        return round(max(1.0, min(100.0, score)), 1)

    def _effective_smart_weight_unlocked(self, st: _AccountRouteState, base_weight: int, now: float, *, file_size_hint: int = 0) -> float:
        err_rate = self._error_rate_unlocked(st)
        eff = float(max(1, base_weight)) * max(0.15, 1.0 - err_rate * 0.85)
        if st.ewma_resolve_ms > 0:
            lat_mult = min(1.6, max(0.25, 300.0 / max(st.ewma_resolve_ms, 80.0)))
            eff *= lat_mult
        if file_size_hint >= 500 * 1024 * 1024 and st.vip_limited_until > now:
            eff *= 0.05
        return max(0.5, eff)

    def _pick_swrr_unlocked(
        self,
        drive_key: str,
        pool: list[tuple[DriveAccount, float]],
    ) -> list[DriveAccount]:
        if len(pool) <= 1:
            return [a for a, _ in pool]
        sig = tuple(sorted(int(a.id) for a, _ in pool))
        key = (drive_key, sig)
        cw_map = self._swrr.setdefault(key, {})
        # 清理失效键
        valid_ids = set(sig)
        for k in list(cw_map.keys()):
            if k not in valid_ids:
                cw_map.pop(k, None)
        total_w = sum(max(0.1, w) for _, w in pool)
        best_acc: DriveAccount | None = None
        best_cw = -1e18
        for acc, eff_w in pool:
            aid = int(acc.id)
            cw = float(cw_map.get(aid, 0.0)) + max(0.1, eff_w)
            cw_map[aid] = cw
            if cw > best_cw:
                best_cw = cw
                best_acc = acc
        assert best_acc is not None
        best_id = int(best_acc.id)
        cw_map[best_id] = float(cw_map.get(best_id, 0.0)) - total_w
        rest = [acc for acc, _ in sorted(pool, key=lambda x: (-x[1], int(x[0].id))) if int(acc.id) != best_id]
        return [best_acc] + rest

    def order_candidates(
        self,
        drive_key: str,
        accounts: list[DriveAccount],
        *,
        strategy: str = "priority",
        prefer_cached: bool = True,
        cached_ids: set[int] | None = None,
        file_size_hint: int = 0,
        record_selection: bool = True,
    ) -> list[DriveAccount]:
        """按「缓存精准命中亲和 → 权重分层 → 选路策略（固定主备/平滑加权轮询/智能最优）」排出尝试顺序。"""
        if not accounts:
            return []

        now = time.monotonic()
        weights = {int(a.id): get_account_dl2_weight(a) for a in accounts}

        def _order_group(group: list[DriveAccount]) -> list[DriveAccount]:
            if len(group) <= 1:
                return list(group)
            active_pool = [a for a in group if weights[int(a.id)] > 0]
            backup_pool = [a for a in group if weights[int(a.id)] == 0]
            if not active_pool:
                return list(backup_pool)

            if strategy == "priority":
                return active_pool + backup_pool

            healthy: list[tuple[DriveAccount, float]] = []
            demoted_vip: list[tuple[DriveAccount, float]] = []
            cooling: list[tuple[DriveAccount, float]] = []

            for acc in active_pool:
                aid = int(acc.id)
                st = self._get_or_create_unlocked(aid, str(getattr(acc, "name", "") or ""), drive_key, weights[aid])
                if st.cooldown_until > now:
                    cooling.append((acc, float(weights[aid])))
                elif strategy == "smart" and file_size_hint >= 500 * 1024 * 1024 and st.vip_limited_until > now:
                    eff = self._effective_smart_weight_unlocked(st, weights[aid], now, file_size_hint=file_size_hint)
                    demoted_vip.append((acc, eff))
                else:
                    eff = (
                        self._effective_smart_weight_unlocked(st, weights[aid], now, file_size_hint=file_size_hint)
                        if strategy == "smart"
                        else float(weights[aid])
                    )
                    healthy.append((acc, eff))

            ordered_active: list[DriveAccount] = []
            if healthy:
                ordered_active.extend(self._pick_swrr_unlocked(drive_key, healthy))
            if demoted_vip:
                ordered_active.extend(self._pick_swrr_unlocked(f"{drive_key}:vip", demoted_vip))
            if cooling:
                ordered_active.extend([a for a, _ in sorted(cooling, key=lambda x: -x[1])])
            return ordered_active + backup_pool

        with self._lock:
            for acc in accounts:
                aid = int(acc.id)
                self._get_or_create_unlocked(aid, str(getattr(acc, "name", "") or ""), drive_key, weights[aid])

            if prefer_cached and cached_ids:
                hit_group = [a for a in accounts if int(a.id) in cached_ids]
                miss_group = [a for a in accounts if int(a.id) not in cached_ids]
                if hit_group and miss_group:
                    ordered = _order_group(hit_group) + _order_group(miss_group)
                else:
                    ordered = _order_group(accounts)
            else:
                ordered = _order_group(accounts)

            if record_selection and ordered:
                top = ordered[0]
                st = self._get_or_create_unlocked(int(top.id), str(getattr(top, "name", "") or ""), drive_key, weights[int(top.id)])
                st.selected_count += 1
                st.last_selected_at = time.time()
            return ordered

    def record_outcome(
        self,
        account_id: int,
        account_name: str,
        drive_key: str,
        *,
        ok: bool,
        resolve_ms: float = 0.0,
        error_text: str = "",
        was_failover: bool = False,
        weight: int = 100,
    ) -> None:
        now = time.monotonic()
        cooldown_log_payload: dict[str, Any] | None = None
        with self._lock:
            st = self._get_or_create_unlocked(int(account_id), account_name, drive_key, weight)
            st.outcomes.append(bool(ok))
            if ok:
                st.success_count += 1
                if was_failover:
                    st.failover_in_count += 1
                st.consecutive_errors = 0
                st.cooldown_until = 0.0
                if resolve_ms > 0:
                    st.resolve_ms_window.append(float(resolve_ms))
                    st.ewma_resolve_ms = (
                        float(resolve_ms)
                        if st.ewma_resolve_ms <= 0
                        else round(st.ewma_resolve_ms * 0.65 + float(resolve_ms) * 0.35, 2)
                    )
            else:
                st.error_count += 1
                st.consecutive_errors += 1
                low = str(error_text or "").lower()
                st.last_error = str(error_text or "")[:160] or None
                if any(tok in low for tok in _VIP_LIMIT_TOKENS):
                    st.vip_limited_until = max(st.vip_limited_until, now + 600.0)
                if any(tok in low for tok in _RATE_OR_AUTH_COOLDOWN_TOKENS):
                    cool_s = min(600.0, 120.0 * (2 ** min(3, st.consecutive_errors - 1)))
                    st.cooldown_until = max(st.cooldown_until, now + cool_s)
                    if now - st.last_cooldown_log_at >= 600.0:
                        st.last_cooldown_log_at = now
                        cooldown_log_payload = {
                            "account_id": int(account_id),
                            "account_name": st.account_name or account_name or f"#{account_id}",
                            "drive_type": st.drive_key or drive_key or "drive",
                            "cool_s": int(cool_s),
                            "consecutive_errors": int(st.consecutive_errors),
                            "error_text": st.last_error or "播放触发限流或鉴权冷却",
                        }
        if cooldown_log_payload is not None:
            def _emit_cooldown_log(data: dict[str, Any]) -> None:
                from app.services.drive_accounts import write_drive_account_log

                write_drive_account_log(
                    action="dl2_cooldown",
                    status="failed",
                    account_id=data["account_id"],
                    account_name=data["account_name"],
                    drive_type=data["drive_type"],
                    stage="dl2_play",
                    trigger="auto",
                    error_class="Dl2Cooldown",
                    error_message=data["error_text"],
                    summary_override=f"[{data['drive_type']}] {data['account_name']} 触发 302 播放冷却 {data['cool_s']}s（连续失败 {data['consecutive_errors']} 次）：{data['error_text'][:120]}",
                    extra={"cooldown_seconds": data["cool_s"], "consecutive_errors": data["consecutive_errors"]},
                )

            threading.Thread(
                target=_emit_cooldown_log,
                args=(cooldown_log_payload,),
                name=f"dl2-cooldown-log-{account_id}",
                daemon=True,
            ).start()

    def snapshot(
        self,
        *,
        strategy: str = "priority",
        prefer_cached: bool = True,
        db_accounts: list[DriveAccount] | None = None,
    ) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            seen_ids: set[int] = set()
            items: list[dict[str, Any]] = []
            if db_accounts:
                for acc in db_accounts:
                    aid = int(acc.id)
                    dtype = str(getattr(acc, "drive_type", "") or "").strip()
                    dkey = DL2_DRIVE_TYPE_TO_KEY.get(dtype, dtype)
                    w = get_account_dl2_weight(acc)
                    st = self._get_or_create_unlocked(aid, str(getattr(acc, "name", "") or ""), dkey, w)
                    seen_ids.add(aid)
                    items.append(self._serialize_state_unlocked(st, now))
            for aid, st in self._states.items():
                if aid not in seen_ids:
                    items.append(self._serialize_state_unlocked(st, now))
            items.sort(key=lambda x: (str(x["drive_key"]), -int(x["weight"]), int(x["account_id"])))
            return {
                "strategy": strategy,
                "prefer_cached_account": bool(prefer_cached),
                "accounts": items,
            }

    def _serialize_state_unlocked(self, st: _AccountRouteState, now: float) -> dict[str, Any]:
        avg_ms = (
            round(sum(st.resolve_ms_window) / len(st.resolve_ms_window), 1)
            if st.resolve_ms_window
            else (round(st.ewma_resolve_ms, 1) if st.ewma_resolve_ms > 0 else None)
        )
        cool_rem = max(0, int(round(st.cooldown_until - now))) if st.cooldown_until > now else 0
        vip_rem = max(0, int(round(st.vip_limited_until - now))) if st.vip_limited_until > now else 0
        return {
            "account_id": st.account_id,
            "account_name": st.account_name,
            "drive_key": st.drive_key,
            "weight": st.configured_weight,
            "selected_count": st.selected_count,
            "success_count": st.success_count,
            "error_count": st.error_count,
            "failover_in_count": st.failover_in_count,
            "error_rate": self._error_rate_unlocked(st),
            "avg_resolve_ms": avg_ms,
            "health_score": self._health_score_unlocked(st, now),
            "in_cooldown": cool_rem > 0,
            "cooldown_remaining_s": cool_rem,
            "vip_limited": vip_rem > 0,
            "vip_limited_remaining_s": vip_rem,
            "last_error": st.last_error,
        }


dl2_account_router = _Dl2AccountRouter()


_AUTH_ALERT_LOCK = threading.Lock()
_AUTH_FAIL_TIMESTAMPS: dict[int, deque[float]] = {}
_AUTH_LAST_ALERT_AT: dict[int, float] = {}
_AUTH_ALERT_WINDOW_SEC = 600.0  # 10 分钟窗口内连续 >=3 次 401/403 触发告警
_AUTH_ALERT_THRESHOLD = 3


def _auth_alert_cooldown_sec() -> float:
    raw = os.getenv("DL2_AUTH_ALERT_COOLDOWN_SEC", "21600")
    try:
        return max(60.0, float(str(raw or "21600").strip()))
    except ValueError:
        return 21600.0


def reset_dl2_auth_alert_state() -> None:
    with _AUTH_ALERT_LOCK:
        _AUTH_FAIL_TIMESTAMPS.clear()
        _AUTH_LAST_ALERT_AT.clear()


def record_dl2_auth_success(account_id: int) -> None:
    aid = int(account_id or 0)
    if aid <= 0:
        return
    with _AUTH_ALERT_LOCK:
        _AUTH_FAIL_TIMESTAMPS.pop(aid, None)


def _dispatch_dl2_auth_alert_async(account_id: int, account_name: str, drive_key: str, detail: str) -> None:
    def _worker() -> None:
        try:
            from app.db.session import SessionLocal
            from app.services import operation_logs
            from app.services.notifications import sender as notify_sender

            title = f"网盘播放凭据疑似失效（{drive_key} · {account_name or f'#{account_id}'}）"
            safe_detail = _URL_SCRUB_RE.sub("[redacted-url]", str(detail or "").strip())[:180]
            content = (
                f"/dl2/{drive_key}/ 通道在 10 分钟内连续多次触发鉴权失败（401/403），"
                f"请前往「网盘账号」检查并刷新账号「{account_name or f'#{account_id}'}」的 Cookie / 登录态。\n"
                f"最近错误：{safe_detail or '上游鉴权拒绝'}"
            )
            with SessionLocal() as fresh_db:
                operation_logs.write_operation_log(
                    fresh_db,
                    module="dl2",
                    action="auth_alert",
                    status="warning",
                    trigger="runtime",
                    target_type="drive_account",
                    target_id=str(account_id),
                    target_name=account_name or f"#{account_id}",
                    summary=title,
                    detail={"drive": drive_key, "detail": safe_detail},
                )
                notify_sender.send_runtime(fresh_db, title, content)
                fresh_db.commit()
        except Exception as exc:
            logger.debug("dl2 auth alert dispatch failed account_id=%s err=%s", account_id, exc)

    t = threading.Thread(target=_worker, name=f"dl2-auth-alert-{account_id}", daemon=True)
    t.start()


def record_dl2_auth_failure(
    account_id: int,
    account_name: str,
    drive_key: str,
    detail: str = "",
    *,
    async_dispatch: bool = True,
) -> bool:
    """v2.35.0: 统计单账号 10 分钟内连续 401/403 次数，达到 3 次触发去重通知（默认 6 小时冷却）。"""
    aid = int(account_id or 0)
    if aid <= 0:
        return False
    now = time.monotonic()
    cooldown = _auth_alert_cooldown_sec()
    should_alert = False
    with _AUTH_ALERT_LOCK:
        bucket = _AUTH_FAIL_TIMESTAMPS.setdefault(aid, deque())
        while bucket and (now - bucket[0]) > _AUTH_ALERT_WINDOW_SEC:
            bucket.popleft()
        bucket.append(now)
        last_sent = _AUTH_LAST_ALERT_AT.get(aid, 0.0)
        if len(bucket) >= _AUTH_ALERT_THRESHOLD and (last_sent <= 0.0 or (now - last_sent) >= cooldown):
            should_alert = True
            _AUTH_LAST_ALERT_AT[aid] = now
            bucket.clear()
    if should_alert:
        dl2_stats.record_auth_alert()
        logger.warning(
            "dl2 consecutive auth failure alert triggered account_id=%s drive=%s detail=%s",
            aid,
            drive_key,
            str(detail or "")[:120],
        )
        if async_dispatch:
            _dispatch_dl2_auth_alert_async(aid, str(account_name or ""), drive_key, detail)
    return should_alert


def _candidate_drive_paths(account: DriveAccount, clean_path: str) -> list[str]:
    from app.services.dl302_settings import extract_dl302_strm_scan_base_paths

    direct = f"/{clean_path.lstrip('/')}"
    candidates = [direct]
    base_list = list(extract_dl302_cache_base_paths(account))
    for sb in extract_dl302_strm_scan_base_paths(account):
        if sb not in base_list:
            base_list.append(sb)
    for base in base_list:
        b = base.rstrip("/")
        if b and b != "/" and not direct.startswith(f"{b}/") and direct != b:
            combined = f"{b}/{clean_path.lstrip('/')}"
            if combined not in candidates:
                candidates.append(combined)
    return candidates


def _lookup_cached_meta(db: Session, account_id: int, candidates: list[str]) -> tuple[str | None, bool, int]:
    """只读查现有 lsdir 缓存作 fid/size 提示；返回 (fid, is_dir, size)。"""
    row = (
        db.execute(
            select(
                DriveAccountLsdirCache.fid,
                DriveAccountLsdirCache.is_dir,
                DriveAccountLsdirCache.size,
            ).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.full_path.in_(candidates),
            )
        )
        .first()
    )
    if row is None:
        return None, False, 0
    fid, is_dir, size = row
    return (str(fid).strip() if fid else None), bool(is_dir), int(size or 0)


def _format_exc(exc: Exception) -> str:
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _should_evict_adapter_on_error(exc: Exception) -> bool:
    low = str(exc or "").lower()
    return any(kw in low for kw in _AUTH_EVICT_KEYWORDS)


def _resolve_189_final_cdn_url(url: str, *, user_agent: str = "") -> tuple[str, float, int | None]:
    """v2.21 R2-136 ①：通过模块级 `_HOP_SESSION` 连接池做非跟随 GET 拿最终 CDN Location，消除每次新建 TCP+TLS 握手耗时。"""
    target = str(url or "").strip()
    if not target:
        return target, 0.0, None
    headers: dict[str, str] = {}
    if str(user_agent or "").strip():
        headers["User-Agent"] = str(user_agent).strip()
    hop_started = time.monotonic()
    resp = None
    status_code: int | None = None
    try:
        # v2.22 R2-142: 不设 stream=True（读取完整 302 空体后连接才能真正回池复用，避免每次重付 ~150ms TLS 握手）
        resp = _HOP_SESSION.get(target, allow_redirects=False, stream=False, timeout=5, headers=headers)
        status_code = int(resp.status_code)
        if status_code in (301, 302, 303, 307, 308):
            loc = str(resp.headers.get("Location") or "").strip()
            if loc.startswith(("http://", "https://")) and "cookie=" not in loc.lower():
                hop_ms = round((time.monotonic() - hop_started) * 1000.0, 2)
                return loc, hop_ms, status_code
    except Exception as exc:
        logger.debug("dl2/189 读取最终 CDN Location 失败，回退原直链: %s", _format_exc(exc))
    finally:
        if resp is not None:
            try:
                resp.close()
            except Exception as close_exc:
                logger.debug("dl2/189 关闭 Location 探测响应失败: %s", close_exc)
    hop_ms = round((time.monotonic() - hop_started) * 1000.0, 2)
    return target, hop_ms, status_code


_ADAPTER_INIT_LOCKS_MAXSIZE = 512
_ADAPTER_INIT_LOCKS_GUARD = threading.Lock()
_ADAPTER_INIT_LOCKS: dict[int, threading.Lock] = {}


def _discard_adapter_init_lock(account_id: int) -> None:
    aid = int(account_id)
    with _ADAPTER_INIT_LOCKS_GUARD:
        lock = _ADAPTER_INIT_LOCKS.get(aid)
        if lock is not None and not lock.locked():
            _ADAPTER_INIT_LOCKS.pop(aid, None)


def _prune_adapter_init_locks_locked(*, keep_account_id: int | None = None) -> None:
    if len(_ADAPTER_INIT_LOCKS) <= _ADAPTER_INIT_LOCKS_MAXSIZE:
        return
    for aid in list(_ADAPTER_INIT_LOCKS.keys()):
        if len(_ADAPTER_INIT_LOCKS) <= _ADAPTER_INIT_LOCKS_MAXSIZE:
            break
        if keep_account_id is not None and aid == keep_account_id:
            continue
        lock = _ADAPTER_INIT_LOCKS.get(aid)
        if lock is not None and not lock.locked():
            _ADAPTER_INIT_LOCKS.pop(aid, None)


def _get_adapter_init_lock(account_id: int) -> threading.Lock:
    aid = int(account_id)
    with _ADAPTER_INIT_LOCKS_GUARD:
        lock = _ADAPTER_INIT_LOCKS.get(aid)
        if lock is None:
            lock = threading.Lock()
            _ADAPTER_INIT_LOCKS[aid] = lock
            if len(_ADAPTER_INIT_LOCKS) > _ADAPTER_INIT_LOCKS_MAXSIZE:
                _prune_adapter_init_locks_locked(keep_account_id=aid)
        return lock


def _get_or_init_adapter(account: DriveAccount, drive_key: str, drive_type: str) -> Any:
    """v2.30.0 / v2.38.0: 按 account_id 加锁复用受支持真 302 网盘的已初始化适配器实例（TTLCache 300s），init 失败时驱逐缓存。"""
    account_id = int(account.id)
    cached = dl2_adapter_cache.get(account_id)
    if cached is not None and getattr(cached, "is_active", False):
        return cached

    with _get_adapter_init_lock(account_id):
        cached = dl2_adapter_cache.get(account_id)
        if cached is not None and getattr(cached, "is_active", False):
            return cached

        runtime_config = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
        runtime_cookie = AdapterRegistry.serialize_config(account.drive_type, runtime_config)
        adapter = AdapterFactory.create_adapter(
            drive_type,
            runtime_cookie,
            config=runtime_config,
            account_name=account.name,
        )
        if adapter is None:
            dl2_adapter_cache.pop(account_id)
            raise Dl2NoAccountError(drive_key)
        if not getattr(adapter, "is_active", False):
            ok = False
            try:
                ok = bool(adapter.init())
            except Exception as exc:
                dl2_adapter_cache.pop(account_id)
                raise Dl2UpstreamError(_format_exc(exc)) from exc
            if not ok:
                dl2_adapter_cache.pop(account_id)
                raise Dl2UpstreamError(getattr(adapter, "last_init_error", None) or f"{drive_key} 账号初始化失败")
        dl2_adapter_cache.set(account_id, adapter, ttl_seconds=300.0)
        return adapter


def _get_or_init_189_adapter(account: DriveAccount) -> Any:
    """向后兼容别名：保持现有单测与调用方无缝兼容。"""
    return _get_or_init_adapter(account, "189", "cloud189")


def warmup_dl2_adapters(db: Session) -> dict[str, Any]:
    """v2.30.0: /api/dl2/health 预热所有已配置账号的受支持真 302 驱动适配器缓存。"""
    started = time.monotonic()
    enabled = is_dl2_enabled()
    warmed_drives: list[dict[str, Any]] = []
    if enabled:
        for drive_key, drive_type in sorted(DL2_SUPPORTED.items()):
            account = _select_account(db, drive_type)
            if account is None:
                warmed_drives.append(
                    {
                        "drive": drive_key,
                        "drive_type": drive_type,
                        "configured": False,
                        "account_id": None,
                        "account_name": None,
                        "warmed": False,
                        "error": "无可用启用账号",
                    }
                )
                continue
            try:
                if drive_key == "189":
                    _get_or_init_189_adapter(account)
                else:
                    _get_or_init_adapter(account, drive_key, drive_type)
                warmed_drives.append(
                    {
                        "drive": drive_key,
                        "drive_type": drive_type,
                        "configured": True,
                        "account_id": int(account.id),
                        "account_name": str(account.name or ""),
                        "warmed": True,
                        "error": None,
                    }
                )
            except Exception as exc:
                warmed_drives.append(
                    {
                        "drive": drive_key,
                        "drive_type": drive_type,
                        "configured": True,
                        "account_id": int(account.id),
                        "account_name": str(account.name or ""),
                        "warmed": False,
                        "error": _format_exc(exc)[:200],
                    }
                )
    elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
    configured_items = [item for item in warmed_drives if item.get("configured")]
    ok = enabled and (not configured_items or all(item["warmed"] for item in configured_items))
    return {
        "ok": ok,
        "enabled": enabled,
        "cache_ttl": get_dl2_cache_ttl(),
        "adapter_cache_size": dl2_adapter_cache.size(),
        "supported_drives": sorted(DL2_SUPPORTED.keys()),
        "warmed_drives": warmed_drives,
        "elapsed_ms": elapsed_ms,
    }


def _get_proxy_cache_snapshot() -> dict[str, Any]:
    try:
        from app.services.dl2_stream_proxy import range_block_cache

        return range_block_cache.snapshot()
    except Exception as exc:
        logger.debug("dl2 proxy cache snapshot unavailable: %s", exc)
        return {"enabled": False, "entries": 0, "used_bytes": 0, "hits": 0, "misses": 0}


def _resolve_drive_link(
    db: Session,
    account: DriveAccount,
    drive_key: str,
    clean_path: str,
    *,
    user_agent: str = "",
    cached_fid: str | None = None,
    cached_size: int = 0,
    candidates: list[str] | None = None,
    _retry_after_evict: bool = True,
    quality: str = "",
    quark_download_api: str = "",
    quark_allow_raw_fallback: bool = True,
) -> DirectLink:
    spec = DL2_DRIVE_SPECS.get(drive_key)
    if spec is None:
        raise Dl2DriveUnsupportedError(drive_key)
    account_id = int(account.id)
    adapter = _get_or_init_189_adapter(account) if drive_key == "189" else _get_or_init_adapter(account, drive_key, spec.drive_type)
    cand_list = candidates if candidates is not None else _candidate_drive_paths(account, clean_path)

    if cached_fid is None:
        cached_fid, is_dir, found_size = _lookup_cached_meta(db, account_id, cand_list)
        if not cached_size and found_size:
            cached_size = found_size
        if is_dir:
            raise Dl2PathNotFoundError("目标路径为目录，非可播放文件")

    not_found_errors: list[str] = []
    upstream_errors: list[str] = []

    def _to_header_tuple(hdrs: Any) -> tuple[tuple[str, str], ...]:
        if not isinstance(hdrs, dict):
            return ()
        return tuple((str(k), str(v)) for k, v in hdrs.items() if str(k).strip() and str(v).strip())

    def _finalize(
        raw_url: str,
        fid_val: str,
        resolve_ms: float,
        *,
        upstream_headers: tuple[tuple[str, str], ...] = (),
        file_size: int = 0,
        mode_override: str | None = None,
        quality_val: str = "",
        api_source_val: str = "",
    ) -> DirectLink | None:
        if spec.follow_cdn_hop:
            final_url, hop_ms, hop_status = _resolve_189_final_cdn_url(raw_url, user_agent=user_agent)
            if hop_status in (403, 412) and _retry_after_evict:
                dl2_adapter_cache.pop(account_id)
                return None
        else:
            final_url, hop_ms = raw_url, 0.0
        eff_ttl = min(get_dl2_cache_ttl(), spec.default_ttl)
        eff_mode = mode_override if mode_override in ("redirect", "proxy") else spec.mode
        is_m3u8_url = ".m3u8" in str(final_url or "").lower()
        if is_m3u8_url:
            eff_size = 0
        elif str(api_source_val or "") == "tv_streaming":
            eff_size = int(file_size or 0)
        else:
            eff_size = int(file_size or cached_size or 0)
        return DirectLink(
            url=final_url,
            fid=fid_val,
            account_name=str(account.name),
            resolve_ms=resolve_ms,
            hop_ms=hop_ms,
            mode=eff_mode,
            upstream_headers=upstream_headers,
            account_id=account_id,
            size=eff_size,
            expires_at=_compute_link_expires_at(final_url, eff_ttl),
            quality=str(quality_val or ""),
            api_source=str(api_source_val or ""),
        )

    # 123pan 的 download_info 需要 etag/s3KeyFlag/size，优先通过路径解析拿完整元数据；其余盘支持 fid 直取加速
    can_fast_fid = bool(
        cached_fid
        and drive_key != "123"
        and (hasattr(adapter, "get_download_info_by_fid") or hasattr(adapter, "get_download_url_by_fid"))
    )
    if can_fast_fid and cached_fid:
        t_resolve = time.monotonic()
        try:
            raw_url = ""
            up_hdrs: tuple[tuple[str, str], ...] = ()
            info_size = cached_size
            info_mode: str | None = None
            info_quality = ""
            info_api_source = ""
            if spec.mode == "proxy" and hasattr(adapter, "get_download_info_by_fid"):
                if drive_key == "quark":
                    try:
                        info = adapter.get_download_info_by_fid(
                            cached_fid,
                            user_agent=user_agent,
                            download_api=quark_download_api,
                            quality=quality,
                            allow_raw_fallback=quark_allow_raw_fallback,
                        )
                    except TypeError:
                        info = adapter.get_download_info_by_fid(cached_fid, user_agent=user_agent)
                else:
                    info = adapter.get_download_info_by_fid(cached_fid, user_agent=user_agent)
                raw_url = str((info or {}).get("url") or "").strip() if isinstance(info, dict) else ""
                up_hdrs = _to_header_tuple((info or {}).get("headers") if isinstance(info, dict) else None)
                if isinstance(info, dict):
                    info_mode = str(info.get("mode") or "").strip().lower() or None
                    info_quality = str(info.get("quality") or "").strip()
                    info_api_source = str(info.get("api_source") or "").strip()
                    if info_api_source == "tv_streaming" or ".m3u8" in raw_url.lower():
                        info_size = 0 if ".m3u8" in raw_url.lower() else int(info.get("size") or 0)
                    else:
                        info_size = int(info.get("size") or cached_size or 0)
                else:
                    info_size = cached_size
            elif hasattr(adapter, "get_download_url_by_fid"):
                if drive_key == "189" and int(cached_size or 0) > 0:
                    try:
                        raw_url = str(
                            adapter.get_download_url_by_fid(cached_fid, user_agent=user_agent, file_size=int(cached_size)) or ""
                        ).strip()
                    except TypeError:
                        raw_url = str(adapter.get_download_url_by_fid(cached_fid, user_agent=user_agent) or "").strip()
                else:
                    raw_url = str(adapter.get_download_url_by_fid(cached_fid, user_agent=user_agent) or "").strip()
            resolve_ms = round((time.monotonic() - t_resolve) * 1000.0, 2)
            if raw_url:
                link = _finalize(
                    raw_url,
                    cached_fid,
                    resolve_ms,
                    upstream_headers=up_hdrs,
                    file_size=info_size,
                    mode_override=info_mode,
                    quality_val=info_quality,
                    api_source_val=info_api_source,
                )
                if link is not None:
                    return link
                return _resolve_drive_link(
                    db,
                    account,
                    drive_key,
                    clean_path,
                    user_agent=user_agent,
                    cached_fid=cached_fid,
                    cached_size=cached_size,
                    candidates=cand_list,
                    _retry_after_evict=False,
                    quality=quality,
                    quark_download_api=quark_download_api,
                    quark_allow_raw_fallback=quark_allow_raw_fallback,
                )
        except Exception as exc:
            if type(exc).__name__ == "QuarkStreamingUnavailableError":
                raise Dl2QuarkStreamingUnavailableError(str(exc)) from exc
            if _should_evict_adapter_on_error(exc):
                dl2_adapter_cache.pop(account_id)
            logger.debug("dl2/%s 缓存 fid=%s 直取失败，降级路径遍历: %s", drive_key, cached_fid, _format_exc(exc))

    # 完整遍历所有候选路径（含同步根目录前缀拼接），再汇总定最终错误类型
    for cand in cand_list:
        t_resolve = time.monotonic()
        try:
            if drive_key == "quark":
                try:
                    result = adapter.resolve_download_by_path(
                        cand,
                        user_agent=user_agent,
                        download_api=quark_download_api,
                        quality=quality,
                        allow_raw_fallback=quark_allow_raw_fallback,
                    )
                except TypeError:
                    result = adapter.resolve_download_by_path(cand, user_agent=user_agent)
            else:
                result = adapter.resolve_download_by_path(cand, user_agent=user_agent)
            resolve_ms = round((time.monotonic() - t_resolve) * 1000.0, 2)
            raw_url = str((result or {}).get("url") or "").strip() if isinstance(result, dict) else ""
            fid = str((result or {}).get("fid") or (result or {}).get("file_id") or "").strip() if isinstance(result, dict) else ""
            up_hdrs = _to_header_tuple((result or {}).get("headers") if isinstance(result, dict) else None)
            res_mode = str((result or {}).get("mode") or "").strip().lower() or None if isinstance(result, dict) else None
            res_quality = str((result or {}).get("quality") or "").strip() if isinstance(result, dict) else ""
            res_api_source = str((result or {}).get("api_source") or "").strip() if isinstance(result, dict) else ""
            if isinstance(result, dict):
                if res_api_source == "tv_streaming" or ".m3u8" in raw_url.lower():
                    info_size = 0 if ".m3u8" in raw_url.lower() else int(result.get("size") or 0)
                else:
                    info_size = int(result.get("size") or cached_size or 0)
            else:
                info_size = cached_size
            if raw_url:
                link = _finalize(
                    raw_url,
                    fid or cached_fid or "",
                    resolve_ms,
                    upstream_headers=up_hdrs,
                    file_size=info_size,
                    mode_override=res_mode,
                    quality_val=res_quality,
                    api_source_val=res_api_source,
                )
                if link is not None:
                    return link
                return _resolve_drive_link(
                    db,
                    account,
                    drive_key,
                    clean_path,
                    user_agent=user_agent,
                    cached_fid=fid or cached_fid,
                    cached_size=cached_size,
                    candidates=cand_list,
                    _retry_after_evict=False,
                    quality=quality,
                    quark_download_api=quark_download_api,
                    quark_allow_raw_fallback=quark_allow_raw_fallback,
                )
            upstream_errors.append(f"RuntimeError: {drive_key} 未返回有效直链 (path={cand})")
        except Dl2Error:
            raise
        except Exception as exc:
            if type(exc).__name__ == "QuarkStreamingUnavailableError":
                raise Dl2QuarkStreamingUnavailableError(str(exc)) from exc
            if _should_evict_adapter_on_error(exc):
                dl2_adapter_cache.pop(account_id)
            msg = str(exc)
            formatted = _format_exc(exc)
            if any(kw in msg for kw in _NOT_FOUND_KEYWORDS):
                not_found_errors.append(formatted)
                continue
            if "cas" in msg.lower() or "family" in msg.lower():
                upstream_errors.append(f"cas_required: {formatted}")
                continue
            upstream_errors.append(formatted)

    if upstream_errors:
        cas_err = next((e for e in upstream_errors if e.startswith("cas_required:")), None)
        raise Dl2UpstreamError(cas_err or upstream_errors[-1])
    if not_found_errors:
        # 第十二区 #5：外部云盘 App 改名/移动/重建导致的缓存 fid 失效自愈（受 3s 防死循环护栏保护）
        if _retry_after_evict and cand_list and account_id > 0:
            primary_cand = str(cand_list[0] or "").strip()
            parent_dir = primary_cand.rsplit("/", 1)[0] or "/"
            try:
                from app.services.cache_freshness_coordinator import report_cache_miss_and_heal
                from app.services.drive_account_lsdir_scan import refresh_drive_account_lsdir_paths

                def _heal_parent_once() -> Any:
                    dl2_adapter_cache.pop(account_id)
                    return refresh_drive_account_lsdir_paths(
                        account_id,
                        savepath=parent_dir,
                        relative_dir_paths=None,
                        source="dl2_redirect.self_heal",
                        recursive_savepath=False,
                        allow_static_path_rescan=True,
                        include_static_base=False,
                        wait_if_busy=False,
                        max_wait_seconds=5.0,
                        trigger_strm=False,
                    )

                heal_res = report_cache_miss_and_heal(
                    db,
                    account,
                    parent_dir,
                    refresh_fn=_heal_parent_once,
                )
                if heal_res.get("healed"):
                    new_fid, new_is_dir, new_size = _lookup_cached_meta(db, account_id, cand_list)
                    if new_fid and not new_is_dir and new_fid != cached_fid:
                        return _resolve_drive_link(
                            db,
                            account,
                            drive_key,
                            clean_path,
                            user_agent=user_agent,
                            cached_fid=new_fid,
                            cached_size=new_size or cached_size,
                            candidates=cand_list,
                            _retry_after_evict=False,
                            quality=quality,
                            quark_download_api=quark_download_api,
                            quark_allow_raw_fallback=quark_allow_raw_fallback,
                        )
            except Exception as heal_exc:
                logger.debug("dl2/%s 缓存自愈跳过 path=%s err=%s", drive_key, clean_path, heal_exc)
        raise Dl2PathNotFoundError(not_found_errors[-1])
    raise Dl2PathNotFoundError(f"网盘中未找到路径：/{clean_path}")


def _resolve_189_link(
    db: Session,
    account: DriveAccount,
    clean_path: str,
    *,
    user_agent: str = "",
    cached_fid: str | None = None,
    cached_size: int = 0,
    candidates: list[str] | None = None,
    _retry_after_evict: bool = True,
) -> DirectLink:
    """向后兼容别名：委托通用 _resolve_drive_link('189')。"""
    return _resolve_drive_link(
        db,
        account,
        "189",
        clean_path,
        user_agent=user_agent,
        cached_fid=cached_fid,
        cached_size=cached_size,
        candidates=candidates,
        _retry_after_evict=_retry_after_evict,
    )


def resolve_direct_link(
    db: Session,
    drive: str,
    path: str,
    *,
    user_agent: str = "",
) -> DirectLink:
    """解析 `/dl2/{drive}/{path}` 直链（支持 189 / 115 / 139 / 123 / aliyun）。"""
    drive_key = str(drive or "").strip().lower()
    if drive_key in DL2_NON_REDIRECTABLE:
        raise Dl2DriveNotRedirectableError(drive_key)
    if drive_key not in DL2_SUPPORTED:
        raise Dl2DriveUnsupportedError(drive_key or "unknown")
    clean_path = normalize_dl2_path(path)
    target_drive_type = DL2_SUPPORTED[drive_key]
    account = _select_account(db, target_drive_type)
    if account is None:
        raise Dl2NoAccountError(drive_key)
    if drive_key == "189":
        return _resolve_189_link(db, account, clean_path, user_agent=user_agent)
    return _resolve_drive_link(db, account, drive_key, clean_path, user_agent=user_agent)


def _resolve_cas_manifest_link(
    db: Session,
    drive_key: str,
    clean_path: str,
    *,
    user_agent: str = "",
    quality: str = "",
    quark_download_api: str = "",
) -> DirectLink:
    """v2.32.0: 解析 `.cas` 多源聚合清单并按「真 302 优先 → 请求驱动优先 → 故障自动切换」返回直链。"""
    from app.services import native_cas
    from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config

    cas_root_dir = ""
    try:
        cfg = load_dl302_config(get_or_create_dl302_setting(db))
        cas_root_dir = str(cfg.get("cas_root_dir") or "").strip()
    except Exception as exc:
        logger.debug("dl2 cas load_dl302_config skipped: %s", exc)

    manifest = native_cas.read_local_cas_manifest(clean_path, cas_root_dir=cas_root_dir)
    preferred_drive = drive_key
    lookup_path = clean_path
    if manifest is None and "/" in clean_path:
        first_seg, rest_path = clean_path.split("/", 1)
        if first_seg.lower() in DL2_SUPPORTED and rest_path.strip("/"):
            preferred_drive = first_seg.lower()
            lookup_path = rest_path
            manifest = native_cas.read_local_cas_manifest(rest_path, cas_root_dir=cas_root_dir)
    if manifest is None:
        # 兼容旧版 CASX `.cas` 哈希侧车与云端标准清单：按需拉取并尝试秒传转换，无法转换时给出明确诊断而非笼统 404
        cloud_res = native_cas.resolve_or_convert_legacy_cas_from_cloud(
            db,
            lookup_path,
            cas_root_dir=cas_root_dir,
            preferred_drive=preferred_drive,
            allow_rapid_materialize=True,
        )
        if cloud_res.get("ok") and isinstance(cloud_res.get("manifest"), dict):
            manifest = cloud_res["manifest"]
        elif cloud_res.get("format") == "legacy_casx_hash":
            raise Dl2Error(
                "DL2_CAS_LEGACY_UNCONVERTED",
                str(cloud_res.get("reason") or f"检测到旧版 CASX 哈希侧车（/{clean_path}），请先执行 CAS 迁移转换"),
                http_status=422,
                detail="旧版 CASX .cas 仅含 sha256/size 哈希信息，需通过「CAS 管理 → 迁移旧版 CASX」转换为标准多源清单后方可播放",
            )
        else:
            raise Dl2PathNotFoundError(
                f"未找到本地 CAS 描述文件：/{clean_path}（标准路径形如 /dl2/cas/<相对媒体路径>[.cas] 或 /dl2/cas/<drive>/<相对媒体路径>[.cas]）"
            )

    sources = [s for s in (manifest.get("sources") or []) if isinstance(s, dict)]
    if not sources:
        raise Dl2PathNotFoundError(f"CAS 描述文件不包含任何可用播放源：/{clean_path}")

    def _source_rank(src: dict[str, Any]) -> tuple[int, int]:
        dkey = str(src.get("drive") or "").strip().lower()
        spec = DL2_DRIVE_SPECS.get(dkey)
        mode_rank = 0 if (spec and spec.mode == "redirect") else 1
        match_rank = 0 if dkey == preferred_drive else 1
        return (mode_rank, match_rank)

    ordered = sorted(sources, key=_source_rank)
    last_err: Exception | None = None
    manifest_size = int(manifest.get("size") or 0)
    for src in ordered:
        dkey = str(src.get("drive") or "").strip().lower()
        if dkey not in DL2_DRIVE_SPECS:
            continue
        acc_id = int(src.get("account_id") or 0)
        acc = db.get(DriveAccount, acc_id) if acc_id > 0 else _select_account(db, DL2_DRIVE_SPECS[dkey].drive_type)
        if acc is None or not bool(getattr(acc, "enabled", False)):
            continue
        src_path = str(src.get("path") or manifest.get("rel_path") or "").strip().lstrip("/")
        src_fid = str(src.get("fid") or "").strip() or None
        if not src_path and not src_fid:
            continue
        try:
            return _resolve_drive_link(
                db,
                acc,
                dkey,
                src_path or str(manifest.get("name") or "media"),
                user_agent=user_agent,
                cached_fid=src_fid,
                cached_size=manifest_size,
                candidates=[f"/{src_path}"] if src_path else [],
                quality=quality if dkey == "quark" else "",
                quark_download_api=quark_download_api if dkey == "quark" else "",
            )
        except Exception as exc:
            last_err = exc
            logger.warning("dl2 cas source failover drive=%s acc=%s err=%s", dkey, acc.id, _format_exc(exc))
            continue

    if isinstance(last_err, Dl2Error):
        raise last_err
    raise Dl2UpstreamError(f"CAS 多源播放均不可用：{last_err or '无启用源账号'}")


def _resolve_auto_drive_key(db: Session, clean_path: str) -> str:
    """v2.33.0: 兼容旧 `/dl/auto/<path>` 链接——按 lsdir 缓存自动匹配拥有该文件的启用账号（真 302 优先）。"""
    accounts = (
        db.execute(
            select(DriveAccount)
            .where(DriveAccount.enabled.is_(True))
            .order_by(DriveAccount.priority.asc(), DriveAccount.id.asc())
        )
        .scalars()
        .all()
    )
    matches: list[tuple[int, int, str]] = []
    for idx, acc in enumerate(accounts):
        dkey = DL2_DRIVE_TYPE_TO_KEY.get(str(acc.drive_type or "").strip())
        if not dkey:
            continue
        spec = DL2_DRIVE_SPECS.get(dkey)
        if spec is None:
            continue
        cands = _candidate_drive_paths(acc, clean_path)
        fid, is_dir, _size = _lookup_cached_meta(db, int(acc.id), cands)
        if fid and not is_dir:
            mode_rank = 0 if spec.mode == "redirect" else 1
            matches.append((mode_rank, idx, dkey))
    if matches:
        matches.sort()
        return matches[0][2]
    # 缓存未命中时回退首个受支持已启用账号（真 302 优先）
    for mode_want in ("redirect", "proxy"):
        for acc in accounts:
            dkey = DL2_DRIVE_TYPE_TO_KEY.get(str(acc.drive_type or "").strip())
            if dkey and DL2_DRIVE_SPECS[dkey].mode == mode_want:
                return dkey
    raise Dl2NoAccountError("auto")


def resolve_for_redirect(
    db: Session,
    drive: str,
    path: str,
    *,
    user_agent: str = "",
    nocache: bool = False,
    is_head: bool = False,
    from_prewarm: bool = False,
    quality: str = "",
) -> tuple[DirectLink, str, float, float]:
    """统一入口：查缓存（115 自动按 UA 分桶，支持 .cas 多源故障转移与 /dl/auto 智能匹配），未命中走 single-flight 并发去重。

    返回 (DirectLink, cache_state["hit"|"miss"|"prewarm"], resolve_ms, hop_ms)。
    """
    drive_key = str(drive or "").strip().lower()
    clean_path = normalize_dl2_path(path)
    if drive_key == "auto":
        drive_key = _resolve_auto_drive_key(db, clean_path)
    # D-17: 全面支持 `/dl2/cas/<path>[.cas]`、`/dl2/cas/<drive>/<path>[.cas]` 以及 `/dl2/<drive>/cas/<path>[.cas]`
    is_cas_route = drive_key == "cas"
    is_drive_cas_path = (
        drive_key in DL2_SUPPORTED
        and (
            clean_path.lower().endswith(".cas")
            or clean_path.lower().startswith("cas/")
        )
    )
    if is_cas_route or is_drive_cas_path:
        ua_norm = str(user_agent or "").strip()
        cas_ua_bucket = hashlib.sha1(ua_norm.encode("utf-8", errors="ignore")).hexdigest()[:12] if ua_norm else "default"
        cas_q = str(quality or "").strip().lower()
        if cas_q in {"original", "raw", "source"}:
            cas_q = ""
        cas_opts = get_dl2_playback_options(db)
        cas_quark_api = str(cas_opts.get("quark_download_api") or "auto").strip().lower()
        cas_cache_key: tuple[Any, ...] = ("cas", drive_key, clean_path, cas_ua_bucket, f"q:{cas_q or 'raw'}", f"api:{cas_quark_api}")
        cas_ttl = min(get_dl2_cache_ttl(), 600)
        if not nocache:
            cached_link, cache_state = dl2_link_cache.get_with_state(cas_cache_key, consume_prewarm=(not is_head and not from_prewarm))
            if cached_link is not None:
                return cached_link, cache_state, 0.0, 0.0
        else:
            dl2_link_cache.pop(cas_cache_key)
        try:
            def _do_cas_resolve() -> DirectLink:
                return _resolve_cas_manifest_link(
                    db,
                    drive_key,
                    clean_path,
                    user_agent=user_agent,
                    quality=cas_q,
                    quark_download_api=cas_quark_api,
                )

            sf_key = ("nocache",) + cas_cache_key if nocache else cas_cache_key
            link, shared = dl2_single_flight.do(sf_key, _do_cas_resolve)
            if not shared:
                dl2_stats.record_resolve(resolve_ms=link.resolve_ms, hop_ms=link.hop_ms)
                dl2_link_cache.set(cas_cache_key, link, ttl_seconds=cas_ttl, from_prewarm=from_prewarm)
            return link, ("hit" if shared else "miss"), (0.0 if shared else link.resolve_ms), (0.0 if shared else link.hop_ms)
        except Dl2PathNotFoundError:
            # 显式 `/dl2/cas/...` 找不到时直接 404（绝不跌落 501）；`/dl2/<drive>/cas/...` 可继续回退普通网盘路径
            if is_cas_route or clean_path.lower().endswith(".cas"):
                raise

    if drive_key in DL2_NON_REDIRECTABLE:
        raise Dl2DriveNotRedirectableError(drive_key)
    if drive_key not in DL2_SUPPORTED:
        raise Dl2DriveUnsupportedError(drive_key or "unknown")
    spec = DL2_DRIVE_SPECS[drive_key]
    target_drive_type = DL2_SUPPORTED[drive_key]
    raw_accounts = _select_accounts(db, target_drive_type)
    if not raw_accounts:
        raise Dl2NoAccountError(drive_key)

    # v2.38.1: 预查各同盘账号的 lsdir 本地缓存元数据，用于「缓存精准命中优先」与大文件会员限速避让
    meta_by_account: dict[int, tuple[list[str], str | None, bool, int]] = {}
    cached_hit_ids: set[int] = set()
    file_size_hint = 0
    for acc in raw_accounts:
        aid = int(acc.id)
        cands = _candidate_drive_paths(acc, clean_path)
        c_fid, c_is_dir, c_size = _lookup_cached_meta(db, aid, cands)
        meta_by_account[aid] = (cands, c_fid, c_is_dir, int(c_size or 0))
        if c_fid and not c_is_dir:
            cached_hit_ids.add(aid)
        if c_size and int(c_size) > file_size_hint:
            file_size_hint = int(c_size)

    ua_bucket = ""
    if spec.ua_bound:
        ua_norm = str(user_agent or "").strip()
        ua_bucket = hashlib.sha1(ua_norm.encode("utf-8", errors="ignore")).hexdigest()[:12] if ua_norm else "default"

    eff_quality = str(quality or "").strip().lower() if drive_key == "quark" else ""
    if eff_quality in {"original", "raw", "source"}:
        eff_quality = ""
    playback_opts = get_dl2_playback_options(db)
    quark_download_api = str(playback_opts.get("quark_download_api") or "auto").strip().lower()
    quark_streaming_fallback = str(playback_opts.get("quark_streaming_fallback") or "fallback_raw").strip().lower()
    quark_allow_raw_fallback = quark_streaming_fallback != "strict"

    def _make_cache_key(aid: int, size_val: int) -> tuple[Any, ...]:
        base = (
            (int(aid), clean_path, int(size_val or 0), ua_bucket)
            if spec.ua_bound
            else (int(aid), clean_path, int(size_val or 0))
        )
        if drive_key == "quark":
            return base + (f"api:{quark_download_api}", f"q:{eff_quality or 'raw'}", f"fb:{quark_streaming_fallback}")
        return base

    route_strategy, prefer_cached = get_dl2_routing_policy(db)
    cache_ttl = min(get_dl2_cache_ttl(), spec.default_ttl)

    # v2.38.2 P1-2: 热直链缓存亲和——非 nocache 请求先查候选池热缓存（优先未冷却账号），
    # 避免单次播放的 HEAD + 多段 Range 连续推进 SWRR 权重造成 N 倍冷解析与快缓击穿。
    if not nocache:
        probe_order = (
            [a for a in raw_accounts if int(a.id) in cached_hit_ids]
            + [a for a in raw_accounts if int(a.id) not in cached_hit_ids]
            if prefer_cached and cached_hit_ids
            else list(raw_accounts)
        )
        cooling_fallback: tuple[DirectLink, str] | None = None
        for cand_acc in probe_order:
            cand_id = int(cand_acc.id)
            _, _, cand_is_dir, cand_size = meta_by_account[cand_id]
            if cand_is_dir:
                continue
            cand_key = _make_cache_key(cand_id, cand_size)
            hit_link, hit_state = dl2_link_cache.get_with_state(
                cand_key,
                consume_prewarm=(not is_head and not from_prewarm),
            )
            if hit_link is not None:
                if not dl2_account_router.is_in_cooldown(cand_id):
                    return hit_link, hit_state, 0.0, 0.0
                if cooling_fallback is None:
                    cooling_fallback = (hit_link, hit_state)
        if cooling_fallback is not None:
            return cooling_fallback[0], cooling_fallback[1], 0.0, 0.0
    else:
        for acc in raw_accounts:
            dl2_link_cache.evict_account_path(int(acc.id), clean_path)

    accounts = dl2_account_router.order_candidates(
        drive_key,
        raw_accounts,
        strategy=route_strategy,
        prefer_cached=prefer_cached,
        cached_ids=cached_hit_ids,
        file_size_hint=file_size_hint,
        record_selection=(not from_prewarm),
    )
    account = accounts[0]

    account_id = int(account.id)
    candidates, cached_fid, is_dir, cached_size = meta_by_account[account_id]
    if is_dir:
        # 仅当所有候选账号在本地缓存中均明确为目录时才提前 404；尚未建缓存的备选号仍需放行探测
        if all(bool(meta_by_account[int(a.id)][2]) for a in accounts):
            raise Dl2PathNotFoundError("目标路径为目录，非可播放文件")

    cache_key: tuple[Any, ...] = _make_cache_key(account_id, int(cached_size or 0))

    def _resolve_for_single_account(acc: DriveAccount, acc_cands: list[str], acc_fid: str | None, acc_size: int) -> DirectLink:
        if drive_key == "189":
            return _resolve_189_link(
                db,
                acc,
                clean_path,
                user_agent=user_agent,
                cached_fid=acc_fid,
                cached_size=int(acc_size or 0),
                candidates=acc_cands,
            )
        return _resolve_drive_link(
            db,
            acc,
            drive_key,
            clean_path,
            user_agent=user_agent,
            cached_fid=acc_fid,
            cached_size=int(acc_size or 0),
            candidates=acc_cands,
            quality=eff_quality,
            quark_download_api=quark_download_api,
            quark_allow_raw_fallback=quark_allow_raw_fallback,
        )

    def _do_resolve() -> DirectLink:
        if not nocache:
            rechecked, _ = dl2_link_cache.get_with_state(cache_key, consume_prewarm=False)
            if rechecked is not None:
                return rechecked
        primary_exc: Exception | None = None
        link: DirectLink | None = None
        resolved_account_id = account_id
        resolved_size = int(cached_size or 0)
        try:
            if is_dir:
                raise Dl2PathNotFoundError("目标路径为目录，非可播放文件")
            link = _resolve_for_single_account(account, candidates, cached_fid, int(cached_size or 0))
            record_dl2_auth_success(account_id)
            dl2_account_router.record_outcome(
                account_id,
                str(getattr(account, "name", "") or ""),
                drive_key,
                ok=True,
                resolve_ms=link.resolve_ms,
                weight=get_account_dl2_weight(account),
            )
        except Exception as exc:
            primary_exc = exc
            dl2_account_router.record_outcome(
                account_id,
                str(getattr(account, "name", "") or ""),
                drive_key,
                ok=False,
                error_text=str(exc),
                weight=get_account_dl2_weight(account),
            )
            if _should_evict_adapter_on_error(exc):
                dl2_adapter_cache.pop(account_id)
                record_dl2_auth_failure(account_id, str(getattr(account, "name", "") or ""), drive_key, str(exc))
            # v2.35.0 / v2.38.1: 同类型存在备用启用账号时按选路排序依次自动故障切换
            for backup_acc in accounts[1:]:
                b_id = int(backup_acc.id)
                b_cands, b_fid, b_is_dir, b_size = meta_by_account.get(b_id) or (
                    _candidate_drive_paths(backup_acc, clean_path),
                    None,
                    False,
                    0,
                )
                if b_is_dir:
                    continue
                try:
                    link = _resolve_for_single_account(backup_acc, b_cands, b_fid, int(b_size or 0))
                    resolved_account_id = b_id
                    resolved_size = int(b_size or 0)
                    record_dl2_auth_success(b_id)
                    dl2_account_router.record_outcome(
                        b_id,
                        str(getattr(backup_acc, "name", "") or ""),
                        drive_key,
                        ok=True,
                        resolve_ms=link.resolve_ms,
                        was_failover=True,
                        weight=get_account_dl2_weight(backup_acc),
                    )
                    dl2_stats.record_failover()
                    logger.info(
                        "dl2 failover succeeded drive=%s path=%s from_account_id=%s to_account_id=%s",
                        drive_key,
                        clean_path[:120],
                        account_id,
                        b_id,
                    )
                    break
                except Exception as b_exc:
                    dl2_account_router.record_outcome(
                        b_id,
                        str(getattr(backup_acc, "name", "") or ""),
                        drive_key,
                        ok=False,
                        error_text=str(b_exc),
                        weight=get_account_dl2_weight(backup_acc),
                    )
                    if _should_evict_adapter_on_error(b_exc):
                        dl2_adapter_cache.pop(b_id)
                        record_dl2_auth_failure(b_id, str(getattr(backup_acc, "name", "") or ""), drive_key, str(b_exc))
                    logger.debug("dl2 failover candidate skipped account_id=%s err=%s", b_id, b_exc)
            if link is None:
                raise primary_exc

        dl2_stats.record_resolve(resolve_ms=link.resolve_ms, hop_ms=link.hop_ms)
        eff_cache_ttl = float(cache_ttl)
        if link.expires_at > 0:
            eff_cache_ttl = min(eff_cache_ttl, max(5.0, link.expires_at - time.time()))
        # v2.38.2 P1-1: 始终按实际解析成功的账号 ID 写缓存键，避免 Failover 写入主选账号错误键导致死链无法逐出
        actual_account_id = int(link.account_id or resolved_account_id)
        actual_cache_key = _make_cache_key(actual_account_id, resolved_size)
        dl2_link_cache.set(actual_cache_key, link, ttl_seconds=eff_cache_ttl, from_prewarm=from_prewarm)
        if from_prewarm:
            dl2_stats.record_prewarm_populated(1)
        return link

    if nocache:
        link, _shared = dl2_single_flight.do(("nocache",) + cache_key, _do_resolve)
        return link, "miss", link.resolve_ms, link.hop_ms

    link, shared = dl2_single_flight.do(cache_key, _do_resolve)
    if shared:
        return link, "hit", 0.0, 0.0
    return link, ("prewarm" if from_prewarm else "miss"), link.resolve_ms, link.hop_ms


_PREWARM_INFLIGHT_LOCK = threading.Lock()
_PREWARM_INFLIGHT = False


def extract_dl2_prewarm_targets(
    urls: Iterable[str],
    *,
    limit: int | None = None,
    include_ua_bound: bool = False,
) -> list[tuple[str, str]]:
    """从 `.strm` 内容 URL 列表中提取受支持真 302 驱动的 (drive, rel_path) 去重清单。

    v2.37.1: 默认跳过强 UA 绑定网盘（如 115 `ua_bound=True`），避免后台合成 UA 高频刷 `downurl`
    既无法被真实播放器命中、又消耗直链额度触发风控。
    """
    cap = max(1, int(limit if limit is not None else get_dl2_prewarm_limit()))
    targets: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw_url in urls:
        text = str(raw_url or "").strip()
        if not text:
            continue
        m = _STRM_DL_RE.search(text)
        if not m:
            continue
        drive = m.group(1).strip().lower()
        spec = DL2_DRIVE_SPECS.get(drive)
        if spec is None:
            continue
        if spec.ua_bound and not include_ua_bound:
            continue
        # /dl/<proxy_drive>/ 未走 /dl2/ 时不预热；显式 /dl2/<drive>/ 或真 302 驱动均参与预热
        if spec.mode == "proxy" and "/dl2/" not in text:
            continue
        rel_path = m.group(2).strip().lstrip("/")
        if not rel_path:
            continue
        key = (drive, rel_path)
        if key in seen:
            continue
        seen.add(key)
        targets.append(key)
        if len(targets) >= cap:
            break
    return targets


def prewarm_dl2_targets_sync(
    targets: list[tuple[str, str]],
    *,
    db_session_factory: Callable[[], Session] | None = None,
    pacing_seconds: float = 0.2,
    max_workers: int = 2,
) -> int:
    """同步执行一批预热目标（并发 <= 2、间隔 200ms，失败仅 debug 日志），供后台线程与单测复用。"""
    if not targets or not is_dl2_enabled() or not is_dl2_prewarm_enabled():
        return 0
    if db_session_factory is None:
        from app.db.session import SessionLocal

        db_session_factory = SessionLocal

    warmed = 0
    warmed_lock = threading.Lock()

    def _warm_one(item: tuple[str, str]) -> None:
        nonlocal warmed
        drive_key, raw_path = item
        db = db_session_factory()
        try:
            _, state, _, _ = resolve_for_redirect(
                db,
                drive_key,
                raw_path,
                nocache=False,
                is_head=False,
                from_prewarm=True,
            )
            if state == "prewarm":
                with warmed_lock:
                    warmed += 1
        except Exception as exc:
            logger.debug("dl2 预热跳过 drive=%s path=%s err=%s", drive_key, raw_path[:120], _format_exc(exc))
        finally:
            try:
                db.close()
            except Exception as close_exc:
                logger.debug("dl2 预热关闭会话失败: %s", close_exc)

    workers = max(1, min(int(max_workers or 2), 2))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="dl2-prewarm") as pool:
        futures = []
        for idx, item in enumerate(targets):
            futures.append(pool.submit(_warm_one, item))
            if pacing_seconds > 0 and idx < len(targets) - 1:
                time.sleep(pacing_seconds)
        for fut in futures:
            try:
                fut.result(timeout=35.0)
            except Exception as exc:
                logger.debug("dl2 预热任务异常: %s", _format_exc(exc))
    return warmed


def prewarm_dl2_urls_async(
    urls: Iterable[str],
    *,
    trigger: str = "strm",
    force_in_testing: bool = False,
) -> int:
    """v2.21 R2-136 ③ / v2.37.1：`.strm` 写入完成后单飞异步限速预热 `/dl2/` 缓存（并发 1、间隔 450ms、跳过 115 等 UA 绑定盘）。"""
    global _PREWARM_INFLIGHT
    if not is_dl2_enabled() or not is_dl2_prewarm_enabled():
        return 0
    if os.getenv("XXM_TESTING") == "1" and not force_in_testing:
        return 0
    targets = extract_dl2_prewarm_targets(urls)
    if not targets:
        return 0
    with _PREWARM_INFLIGHT_LOCK:
        if _PREWARM_INFLIGHT:
            logger.debug("dl2 异步预热已有在途批次，跳过重叠触发 trigger=%s targets=%d", trigger, len(targets))
            return 0
        _PREWARM_INFLIGHT = True

    def _runner() -> None:
        global _PREWARM_INFLIGHT
        try:
            cnt = prewarm_dl2_targets_sync(targets, pacing_seconds=0.45, max_workers=1)
            logger.debug("dl2 异步预热完成 trigger=%s targets=%d warmed=%d", trigger, len(targets), cnt)
        except Exception as exc:
            logger.debug("dl2 异步预热线程异常 trigger=%s err=%s", trigger, _format_exc(exc))
        finally:
            with _PREWARM_INFLIGHT_LOCK:
                _PREWARM_INFLIGHT = False

    t = threading.Thread(target=_runner, name=f"dl2-prewarm-{trigger}", daemon=True)
    t.start()
    return len(targets)


_NEXT_EP_LOCK = threading.Lock()
_NEXT_EP_RECENT: dict[tuple[str, str], float] = {}
_VIDEO_EXT_SET = frozenset({".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts", ".m2ts", ".flv", ".webm", ".wmv", ".mpg", ".mpeg", ".rmvb", ".iso"})
_NAT_SPLIT_RE = re.compile(r"(\d+)")


def _natural_key(text: str) -> tuple[Any, ...]:
    return tuple(int(tok) if tok.isdigit() else tok.casefold() for tok in _NAT_SPLIT_RE.split(str(text or "")))


def find_next_episode_path(db: Session, *, account_id: int, drive_key: str, clean_path: str) -> str | None:
    """v2.31.0: 从 lsdir 缓存查找同目录下的下一集视频路径（自然排序），用于播放时零阻塞预热下一集。"""
    if account_id <= 0 or "/" not in clean_path:
        return None
    account = db.get(DriveAccount, int(account_id))
    if account is None:
        return None
    candidates = _candidate_drive_paths(account, clean_path)
    matched_full: str | None = None
    matched_prefix = ""
    for cand in candidates:
        row = db.execute(
            select(DriveAccountLsdirCache.full_path).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.full_path == cand,
                DriveAccountLsdirCache.is_dir.is_(False),
            )
        ).first()
        if row is not None:
            matched_full = str(row[0])
            suffix = f"/{clean_path.lstrip('/')}"
            if matched_full.endswith(suffix):
                matched_prefix = matched_full[: len(matched_full) - len(suffix)]
            break
    if not matched_full or "/" not in matched_full:
        return None
    parent_dir = matched_full.rsplit("/", 1)[0]
    if not parent_dir:
        return None
    prefix_like = f"{parent_dir}/%"
    sibling_rows = db.execute(
        select(DriveAccountLsdirCache.full_path).where(
            DriveAccountLsdirCache.account_id == int(account_id),
            DriveAccountLsdirCache.is_dir.is_(False),
            DriveAccountLsdirCache.full_path.like(prefix_like),
        )
    ).scalars().all()
    direct_videos: list[str] = []
    base_len = len(parent_dir) + 1
    for fp in sibling_rows:
        s = str(fp or "")
        tail = s[base_len:]
        if not tail or "/" in tail:
            continue
        dot = tail.rfind(".")
        ext = tail[dot:].lower() if dot >= 0 else ""
        if ext in _VIDEO_EXT_SET:
            direct_videos.append(s)
    if len(direct_videos) < 2:
        return None
    direct_videos.sort(key=_natural_key)
    if matched_full not in direct_videos:
        return None
    idx = direct_videos.index(matched_full)
    if idx + 1 >= len(direct_videos):
        return None
    nxt_full = direct_videos[idx + 1]
    if matched_prefix and nxt_full.startswith(f"{matched_prefix}/"):
        return nxt_full[len(matched_prefix) + 1 :].lstrip("/")
    return nxt_full.lstrip("/")


def schedule_next_episode_prewarm(
    *,
    drive_key: str,
    clean_path: str,
    account_id: int,
    user_agent: str = "",
    quality: str = "",
) -> bool:
    """v2.31.0 提速优化：播放当前集时异步预热同目录下一集直链，切集命中 5ms 内存缓存秒开。"""
    if os.getenv("XXM_TESTING") == "1" or not is_dl2_enabled() or not is_dl2_prewarm_enabled():
        return False
    if account_id <= 0 or drive_key not in DL2_SUPPORTED:
        return False
    now = time.monotonic()
    key = (drive_key, clean_path, str(quality or "").strip().lower())
    with _NEXT_EP_LOCK:
        last = _NEXT_EP_RECENT.get(key, 0.0)
        if now - last < 120.0:
            return False
        _NEXT_EP_RECENT[key] = now
        if len(_NEXT_EP_RECENT) > 512:
            cutoff = now - 300.0
            for k in [kk for kk, ts in _NEXT_EP_RECENT.items() if ts < cutoff]:
                _NEXT_EP_RECENT.pop(k, None)

    def _worker() -> None:
        from app.db.session import SessionLocal

        db = SessionLocal()
        try:
            nxt_path = find_next_episode_path(db, account_id=account_id, drive_key=drive_key, clean_path=clean_path)
            if not nxt_path:
                return
            resolve_for_redirect(
                db,
                drive_key,
                nxt_path,
                user_agent=user_agent,
                nocache=False,
                is_head=False,
                from_prewarm=True,
                quality=quality,
            )
            logger.debug("dl2 下一集自动预热成功 drive=%s cur=%s next=%s", drive_key, clean_path[:80], nxt_path[:80])
        except Exception as exc:
            logger.debug("dl2 下一集自动预热跳过 drive=%s cur=%s err=%s", drive_key, clean_path[:80], _format_exc(exc))
        finally:
            try:
                db.close()
            except Exception as close_exc:
                logger.debug("dl2 下一集预热关闭会话失败: %s", close_exc)

    threading.Thread(target=_worker, name="dl2-next-ep-prewarm", daemon=True).start()
    return True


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


def resolve_for_redirect_in_fresh_session(
    bind: Any,
    drive_key: str,
    clean_path: str,
    *,
    user_agent: str = "",
    nocache: bool = False,
    is_head: bool = False,
    quality: str = "",
):
    """在独立短事务中解析直链（支持传入 bind 保持多库/测试引擎隔离，替代路由层裸 SessionLocal）。"""
    from app.db.session import session_scope

    with session_scope(bind=bind, auto_commit=False) as thread_db:
        return resolve_for_redirect(
            thread_db,
            drive_key,
            clean_path,
            user_agent=user_agent,
            nocache=nocache,
            is_head=is_head,
            quality=quality,
        )
