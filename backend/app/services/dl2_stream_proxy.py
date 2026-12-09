"""v2.31.0 / v2.35.0: 自研 `/dl2/` 服务端 Range 流式反代引擎（夸克 / UC / 光鸭）。

核心提速特性：
1. 进程级持久化 `httpx.AsyncClient` 连接池（`max_keepalive_connections=32`），消除 Emby 探测与进度条 seek 时的反复 TCP+TLS 握手；
2. 有界线程安全 LRU「片头 2 MiB + 片尾 1 MiB」小块内存快缓（默认上限 128 MiB，可通过 `DL2_PROXY_HEAD_TAIL_MB` 配置）：
   - 专门命中 Emby `ffprobe` / Infuse / mpv 开播前对片头元数据与片尾 MKV Cues / MP4 moov 索引的多次 206 Range 探测，1 ms 内存秒回；
3. D-7 P0 上游有限区间窗口循环转发（默认每段 8 MiB，`DL2_PROXY_WINDOW_MB` 可配）：
   - 夸克/UC 等阿里系 CDN 对无 Range / 开放式 `Range: bytes=0-` / 超大区间请求实施 ~100 KB/s 涓流限速，而对有界小区间（如 8 MiB）给足 6–8+ MB/s 满速；
   - 本引擎自动将无 Range、开放式 `bytes=N-` 及跨度超过窗口的大 Range 改写为连续 8 MiB 有界窗口流式拉取（零整段缓存、零 sleep 节拍），同时保持精确的 200/206/416 语义与客户端断连即停；
   - 长片播放中途如遇上游直链过期返回 401/403/412，支持通过 `refresh_upstream` 回调无感续链一次不中断播放；
4. 完整支持 `HEAD` 与 `GET`、`Range` / `If-Range`，绝不向客户端泄露上游 Cookie / Authorization 头。
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from dataclasses import dataclass
import logging
import mimetypes
import os
import re
import threading
import time
from typing import Any, AsyncIterator, Callable
from urllib.parse import urljoin, urlsplit

import httpx
from fastapi import Request
from fastapi.responses import Response, StreamingResponse

from app.core.net_safety import mask_url_credentials, validate_outbound_url
from app.services.dl2_redirect_parts.primitives import guess_media_content_type

logger = logging.getLogger(__name__)

_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)
_REQ_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$", re.IGNORECASE)

HEAD_CACHE_WINDOW_BYTES = 2 * 1024 * 1024  # 片头 2 MiB 窗口
TAIL_CACHE_WINDOW_BYTES = 1 * 1024 * 1024  # 片尾 1 MiB 窗口
MAX_SINGLE_CACHED_RANGE_BYTES = 2 * 1024 * 1024  # 单次 Range <= 2 MiB 才进内存块缓存
STREAM_CHUNK_SIZE = 256 * 1024  # 256 KiB 零缓冲流式转发块
DEFAULT_PROXY_WINDOW_MB = 8  # D-7 P0: 默认每段 8 MiB 有界窗口（夸克/UC CDN 满速区间）
DEFAULT_PROXY_PARALLEL = 1  # 默认 1 保持单路串行兼容；>1 为可选多路并行有界 Range 预取（对全部反代驱动生效）
MAX_PROXY_PARALLEL = 16
_WINDOW_SHORT_READ_MAX_RETRIES = 3

_PASS_THROUGH_RESP_HEADERS = (
    "content-type",
    "content-length",
    "content-range",
    "accept-ranges",
    "etag",
    "last-modified",
    "content-disposition",
)


def _max_cache_bytes() -> int:
    raw = os.getenv("DL2_PROXY_HEAD_TAIL_MB", "128")
    try:
        mb = int(str(raw or "128").strip())
    except ValueError:
        mb = 128
    if mb <= 0:
        return 0
    return max(8, min(mb, 1024)) * 1024 * 1024


def get_proxy_window_bytes() -> int:
    """D-7 P0: 上游有界窗口大小（字节，默认 8 MiB，范围 2–16 MiB；设 0 可关闭窗口切分）。"""
    raw = os.getenv("DL2_PROXY_WINDOW_MB", str(DEFAULT_PROXY_WINDOW_MB))
    try:
        mb = int(str(raw or DEFAULT_PROXY_WINDOW_MB).strip())
    except ValueError:
        mb = DEFAULT_PROXY_WINDOW_MB
    if mb <= 0:
        return 0
    return max(2, min(mb, 16)) * 1024 * 1024


def get_proxy_parallel() -> int:
    """可选多路并行有界 Range 预取并发度（默认 1 保持单路串行，范围 1–16，对全部反代驱动夸克/UC/光鸭生效）。"""
    raw = os.getenv("DL2_PROXY_PARALLEL", str(DEFAULT_PROXY_PARALLEL))
    try:
        val = int(str(raw or DEFAULT_PROXY_PARALLEL).strip())
    except ValueError:
        val = DEFAULT_PROXY_PARALLEL
    if val <= 1:
        return 1
    return min(val, MAX_PROXY_PARALLEL)


@dataclass(slots=True)
class _CachedRangeChunk:
    status_code: int
    body: bytes
    headers: dict[str, str]
    expires_at: float


class _RangeBlockCache:
    """线程安全有界字节 LRU 缓存（专存片头/片尾小块 Range 响应）与转发指标统计。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._store: OrderedDict[tuple[Any, ...], _CachedRangeChunk] = OrderedDict()
        self._total_bytes = 0
        self._hits = 0
        self._misses = 0
        self._proxied_requests = 0
        self._proxied_bytes = 0
        self._windowed_requests = 0
        self._parallel_windows = 0
        self._prefetch_bytes = 0
        self._upstream_connect_errors = 0
        self._upstream_4xx = 0
        self._upstream_5xx = 0
        self._refresh_retries = 0
        self._refresh_failures = 0
        self._head_fallbacks = 0

    def get(self, key: tuple[Any, ...]) -> _CachedRangeChunk | None:
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                self._misses += 1
                return None
            if now >= entry.expires_at:
                self._store.pop(key, None)
                self._total_bytes = max(0, self._total_bytes - len(entry.body))
                self._misses += 1
                return None
            self._store.move_to_end(key)
            self._hits += 1
            return entry

    def set(self, key: tuple[Any, ...], chunk: _CachedRangeChunk) -> None:
        cap = _max_cache_bytes()
        size = len(chunk.body)
        if cap <= 0 or size <= 0 or size > MAX_SINGLE_CACHED_RANGE_BYTES:
            return
        with self._lock:
            old = self._store.pop(key, None)
            if old is not None:
                self._total_bytes = max(0, self._total_bytes - len(old.body))
            while self._total_bytes + size > cap and self._store:
                _, evicted = self._store.popitem(last=False)
                self._total_bytes = max(0, self._total_bytes - len(evicted.body))
            if self._total_bytes + size <= cap:
                self._store[key] = chunk
                self._total_bytes += size

    def record_proxied(self, nbytes: int, *, windowed: bool = False) -> None:
        with self._lock:
            self._proxied_requests += 1
            self._proxied_bytes += max(0, int(nbytes))
            if windowed:
                self._windowed_requests += 1

    def record_prefetch(self, nbytes: int) -> None:
        with self._lock:
            self._parallel_windows += 1
            self._prefetch_bytes += max(0, int(nbytes))

    def record_upstream_connect_error(self) -> None:
        with self._lock:
            self._upstream_connect_errors += 1

    def record_upstream_status(self, status_code: int) -> None:
        code = int(status_code or 0)
        if code < 400:
            return
        with self._lock:
            if code >= 500:
                self._upstream_5xx += 1
            else:
                self._upstream_4xx += 1

    def record_refresh_retry(self, *, failed: bool = False) -> None:
        with self._lock:
            self._refresh_retries += 1
            if failed:
                self._refresh_failures += 1

    def record_head_fallback(self) -> None:
        with self._lock:
            self._head_fallbacks += 1

    def clear(self) -> int:
        with self._lock:
            cleared = len(self._store)
            self._store.clear()
            self._total_bytes = 0
            return cleared

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            expired = [k for k, v in self._store.items() if now >= v.expires_at]
            for k in expired:
                ev = self._store.pop(k, None)
                if ev is not None:
                    self._total_bytes = max(0, self._total_bytes - len(ev.body))
            total_range = self._hits + self._misses
            return {
                "enabled": _max_cache_bytes() > 0,
                "max_bytes": _max_cache_bytes(),
                "used_bytes": self._total_bytes,
                "entries": len(self._store),
                "hits": self._hits,
                "misses": self._misses,
                "hit_rate": round(self._hits / total_range, 4) if total_range > 0 else 0.0,
                "proxied_requests": self._proxied_requests,
                "proxied_bytes": self._proxied_bytes,
                "windowed_requests": self._windowed_requests,
                "window_bytes": get_proxy_window_bytes(),
                "proxy_parallel": get_proxy_parallel(),
                "parallel_windows": self._parallel_windows,
                "prefetch_bytes": self._prefetch_bytes,
                "upstream_connect_errors": self._upstream_connect_errors,
                "upstream_4xx": self._upstream_4xx,
                "upstream_5xx": self._upstream_5xx,
                "refresh_retries": self._refresh_retries,
                "refresh_failures": self._refresh_failures,
                "head_fallbacks": self._head_fallbacks,
            }


range_block_cache = _RangeBlockCache()

_async_client_lock = threading.Lock()
_async_client: httpx.AsyncClient | None = None
_proxy_async_clients: OrderedDict[str, httpx.AsyncClient] = OrderedDict()
_retired_proxy_clients: list[tuple[float, httpx.AsyncClient]] = []
_MAX_PROXY_ASYNC_CLIENTS = 32
_EVICTED_CLIENT_GRACE_SEC = 120.0
_MAX_STREAM_REDIRECT_HOPS = 5


def _build_stream_async_client(*, proxy_url: str = "") -> httpx.AsyncClient:
    parallel = get_proxy_parallel()
    kwargs: dict[str, Any] = {
        # M-14: 禁止 httpx 自动跟跳，统一走 _send_with_safe_redirects 手动逐跳 SSRF 校验与跨源剥头
        "follow_redirects": False,
        "timeout": httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0),
        "limits": httpx.Limits(
            max_connections=max(64, parallel * 16),
            max_keepalive_connections=max(32, parallel * 8),
            keepalive_expiry=60.0,
        ),
    }
    if proxy_url:
        kwargs["proxy"] = proxy_url
    return httpx.AsyncClient(**kwargs)


def _get_async_client() -> httpx.AsyncClient:
    global _async_client
    with _async_client_lock:
        if _async_client is None or _async_client.is_closed:
            _async_client = _build_stream_async_client()
        return _async_client


def _get_async_client_for_proxy(proxy_url: str = "") -> httpx.AsyncClient:
    clean_proxy = str(proxy_url or "").strip()
    if not clean_proxy:
        return _get_async_client()
    with _async_client_lock:
        existing = _proxy_async_clients.get(clean_proxy)
        if existing is not None and not existing.is_closed:
            _proxy_async_clients.move_to_end(clean_proxy)
            return existing
        client = _build_stream_async_client(proxy_url=clean_proxy)
        _proxy_async_clients[clean_proxy] = client
        _proxy_async_clients.move_to_end(clean_proxy)
        while len(_proxy_async_clients) > _MAX_PROXY_ASYNC_CLIENTS:
            _, evicted = _proxy_async_clients.popitem(last=False)
            # P1-R8: 延迟关闭被 LRU 驱逐的代理客户端，防止强关正在流式传输中的在途响应
            _retired_proxy_clients.append((time.monotonic() + _EVICTED_CLIENT_GRACE_SEC, evicted))
        now_m = time.monotonic()
        due_close = [c for exp, c in _retired_proxy_clients if now_m >= exp]
        if due_close:
            _retired_proxy_clients[:] = [(exp, c) for exp, c in _retired_proxy_clients if now_m < exp]
            for old_c in due_close:
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(old_c.aclose())
                except RuntimeError as exc:
                    logger.debug("retired proxy async client close deferred: %s", exc)
        return client


def _should_resolve_dns_for_client(client: Any) -> bool:
    if not isinstance(client, httpx.AsyncClient):
        return False
    transport = getattr(client, "_transport", None)
    if isinstance(transport, httpx.MockTransport):
        return False
    return True


def _strip_cross_origin_headers(headers: dict[str, str]) -> dict[str, str]:
    sensitive = {"cookie", "authorization", "referer"}
    return {k: v for k, v in headers.items() if str(k).lower() not in sensitive}


async def _send_with_safe_redirects(
    client: Any,
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    stream: bool = False,
    max_hops: int = _MAX_STREAM_REDIRECT_HOPS,
) -> httpx.Response:
    """M-14: 手动逐跳 SSRF 校验（禁止内网/回环/元数据）+ 跨源跳转剥离 Cookie/Authorization/Referer。"""
    cur_url = str(url or "").strip()
    cur_method = str(method or "GET").upper()
    cur_headers = dict(headers or {})
    resolve_dns = _should_resolve_dns_for_client(client)
    p0 = urlsplit(cur_url)
    initial_origin = f"{p0.scheme.lower()}://{p0.netloc.lower()}" if p0.scheme and p0.netloc else ""

    for _hop in range(max(0, int(max_hops)) + 1):
        validate_outbound_url(
            cur_url,
            allow_private_networks=False,
            allow_loopback=False,
            resolve_dns=resolve_dns,
        )
        p_cur = urlsplit(cur_url)
        cur_origin = f"{p_cur.scheme.lower()}://{p_cur.netloc.lower()}" if p_cur.scheme and p_cur.netloc else ""
        hop_headers = (
            _strip_cross_origin_headers(cur_headers)
            if (initial_origin and cur_origin and cur_origin != initial_origin)
            else dict(cur_headers)
        )
        if stream:
            req_obj = client.build_request(cur_method, cur_url, headers=hop_headers)
            resp = await client.send(req_obj, stream=True)
        else:
            resp = await client.request(cur_method, cur_url, headers=hop_headers)

        status_code = int(getattr(resp, "status_code", 0) or 0)
        if status_code in (301, 302, 303, 307, 308):
            loc = str(resp.headers.get("location") or resp.headers.get("Location") or "").strip()
            if not loc:
                return resp
            if callable(getattr(resp, "aclose", None)):
                try:
                    await resp.aclose()
                except Exception as close_exc:
                    logger.debug("dl2 stream redirect close intermediate resp skipped: %s", close_exc)
            cur_url = urljoin(cur_url, loc)
            if status_code == 303 and cur_method != "HEAD":
                cur_method = "GET"
            continue
        return resp
    raise ValueError(f"upstream redirect hops exceeded ({max_hops})")


async def shutdown_stream_proxy_client() -> None:
    """P1-3 (M-16): 优雅停机钩子——锁内置 None 后锁外异步关闭流式代理共享 AsyncClient 与单账号代理池。"""
    global _async_client
    with _async_client_lock:
        client = _async_client
        _async_client = None
        proxy_clients = list(_proxy_async_clients.values())
        _proxy_async_clients.clear()
        retired_clients = [c for _exp, c in _retired_proxy_clients]
        _retired_proxy_clients.clear()
    for c in [client, *proxy_clients, *retired_clients]:
        if c is not None and not c.is_closed:
            try:
                await c.aclose()
            except Exception as exc:
                logger.debug("shutdown dl2_stream_proxy async client ignored: %s", exc)


def is_head_or_tail_range(content_range: str | None, content_length: int) -> bool:
    """判断本次 206 响应是否落在片头 2 MiB 或片尾 1 MiB 窗口内（且块大小 <= 2 MiB）。"""
    if content_length <= 0 or content_length > MAX_SINGLE_CACHED_RANGE_BYTES:
        return False
    cr = str(content_range or "").strip()
    m = _CONTENT_RANGE_RE.match(cr)
    if not m:
        return False
    start = int(m.group(1))
    end = int(m.group(2))
    total_raw = m.group(3)
    if start < HEAD_CACHE_WINDOW_BYTES and (end - start + 1) <= HEAD_CACHE_WINDOW_BYTES:
        return True
    if total_raw.isdigit():
        total = int(total_raw)
        if total > 0 and start >= max(0, total - TAIL_CACHE_WINDOW_BYTES):
            return True
    return False


def _is_small_head_or_tail_request(range_header: str | None) -> bool:
    """粗筛请求 Range 是否可能是小块探测（避免对整文件 0- 全量拉流做整块缓冲）。"""
    if not range_header:
        return False
    m = _REQ_RANGE_RE.match(range_header.strip())
    if not m:
        return False
    s_raw, e_raw = m.group(1), m.group(2)
    if s_raw and e_raw:
        start, end = int(s_raw), int(e_raw)
        return end >= start and (end - start + 1) <= MAX_SINGLE_CACHED_RANGE_BYTES
    if not s_raw and e_raw:
        # bytes=-65536 后缀范围请求（典型片尾探测）
        return int(e_raw) <= TAIL_CACHE_WINDOW_BYTES
    return False


def parse_client_range_for_windowing(range_header: str | None, window_bytes: int) -> tuple[str, int, int | None]:
    """解析客户端 Range 以决定是否走 D-7 P0 上游有界窗口循环。

    返回 `(mode, start, req_end)`：
    - `"full"`: 客户端未带 Range，需窗口循环并回 `200 OK`；
    - `"open"`: 客户端带开放式 `bytes=N-`，需窗口循环并回 `206 Partial Content`；
    - `"bounded_large"`: 客户端带超大有界区间（跨度 > window_bytes），需窗口循环并在 `req_end` 截止；
    - `"passthrough"`: 小有界区间（<= window_bytes）、后缀范围或非标准 Range，直接单次透传。
    """
    if window_bytes <= 0:
        return "passthrough", 0, None
    raw = str(range_header or "").strip()
    if not raw:
        return "full", 0, None
    m = _REQ_RANGE_RE.match(raw)
    if not m:
        return "passthrough", 0, None
    s_raw, e_raw = m.group(1), m.group(2)
    if s_raw and not e_raw:
        return "open", int(s_raw), None
    if s_raw and e_raw:
        start = int(s_raw)
        end = int(e_raw)
        if end < start:
            return "passthrough", start, end
        if (end - start + 1) > window_bytes:
            return "bounded_large", start, end
        return "passthrough", start, end
    return "passthrough", 0, None


def _parse_content_range(header_val: str | None) -> tuple[int, int, int] | None:
    m = _CONTENT_RANGE_RE.match(str(header_val or "").strip())
    if not m or not m.group(3).isdigit():
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def _record_windowed_proxy_metrics(drive_key: str, total_sent: int) -> None:
    range_block_cache.record_proxied(total_sent, windowed=True)
    if str(drive_key or "").strip().lower() == "quark" and total_sent > 0:
        from app.services.dl2_redirect import dl2_stats

        dl2_stats.record_quark_window_bytes(total_sent)


async def _iter_parallel_windowed_segments(
    *,
    first_resp: httpx.Response,
    r_start: int,
    r_end: int,
    target_end: int,
    window_bytes: int,
    parallel: int,
    open_segment: Callable[..., Any],
    drive_key: str,
    clean_path: str,
    head_capture_cb: Callable[[bytes], None] | None = None,
    head_capture_limit: int = 0,
) -> AsyncIterator[bytes]:
    """N 路并行有界 Range 预取 + 按 offset 严格升序输出（背压 + 断连立即取消释放全部连接）。"""
    total_sent = 0
    first_open = True
    next_cursor = r_end + 1
    inflight: deque[tuple[int, int, asyncio.Task[bytes | None]]] = deque()
    current_task: asyncio.Task[bytes | None] | None = None
    head_buf = bytearray() if (r_start == 0 and callable(head_capture_cb) and head_capture_limit > 0) else None

    async def _fetch_window(win_start: int, win_end: int) -> bytes | None:
        expected_len = win_end - win_start + 1
        if expected_len <= 0:
            return b""
        buf = bytearray()
        cur_start = win_start
        short_reads = 0
        try:
            while len(buf) < expected_len:
                seg_resp: httpx.Response | None = None
                try:
                    seg_resp = await open_segment(cur_start, win_end, allow_refresh=True)
                    expected_statuses = (206,) if cur_start > 0 else (200, 206)
                    if seg_resp.status_code not in expected_statuses:
                        logger.warning(
                            "dl2 parallel windowed segment status=%s drive=%s path=%s range=%s-%s",
                            seg_resp.status_code,
                            drive_key,
                            clean_path[:120],
                            cur_start,
                            win_end,
                        )
                        return None
                    if seg_resp.status_code == 206:
                        seg_cr = _parse_content_range(seg_resp.headers.get("content-range"))
                        if seg_cr is not None and seg_cr[0] != cur_start:
                            logger.warning(
                                "dl2 parallel content-range start mismatch expected=%s got=%s drive=%s path=%s",
                                cur_start,
                                seg_cr[0],
                                drive_key,
                                clean_path[:120],
                            )
                            return None
                    seg_got = 0
                    remaining = expected_len - len(buf)
                    async for chunk in seg_resp.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE):
                        if not chunk:
                            continue
                        if len(chunk) > remaining:
                            buf.extend(chunk[:remaining])
                            seg_got += remaining
                            remaining = 0
                            break
                        buf.extend(chunk)
                        seg_got += len(chunk)
                        remaining -= len(chunk)
                        if remaining <= 0:
                            break
                finally:
                    if seg_resp is not None:
                        try:
                            await seg_resp.aclose()
                        except Exception as close_exc:
                            logger.debug("dl2 parallel close seg_resp skipped: %s", close_exc)

                if len(buf) >= expected_len:
                    break
                if seg_got <= 0:
                    return None
                short_reads += 1
                if short_reads > _WINDOW_SHORT_READ_MAX_RETRIES:
                    logger.warning(
                        "dl2 parallel windowed short-read exhausted drive=%s path=%s range=%s-%s got=%s/%s",
                        drive_key,
                        clean_path[:120],
                        win_start,
                        win_end,
                        len(buf),
                        expected_len,
                    )
                    return None
                cur_start = win_start + len(buf)

            if buf:
                range_block_cache.record_prefetch(len(buf))
            return bytes(buf)
        except asyncio.CancelledError:
            raise
        except Exception as seg_exc:
            logger.warning(
                "dl2 parallel windowed segment failed drive=%s path=%s range=%s-%s err=%s",
                drive_key,
                clean_path[:120],
                win_start,
                win_end,
                mask_url_credentials(str(seg_exc)),
            )
            return None

    def _refill() -> None:
        nonlocal next_cursor
        while len(inflight) < parallel and next_cursor <= target_end:
            ws = next_cursor
            we = min(ws + window_bytes - 1, target_end)
            next_cursor = we + 1
            inflight.append((ws, we, asyncio.create_task(_fetch_window(ws, we))))

    try:
        # 1) 立即并行启动后续 N 路预取，同时零缓冲流式输出首段（首帧零额外等待）
        _refill()
        seg_sent = 0
        try:
            async for chunk in first_resp.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE):
                if chunk:
                    if head_buf is not None and len(head_buf) < head_capture_limit:
                        remain = head_capture_limit - len(head_buf)
                        head_buf.extend(chunk[:remain])
                    seg_sent += len(chunk)
                    total_sent += len(chunk)
                    yield chunk
        finally:
            first_open = False
            await first_resp.aclose()

        expected_first = r_end - r_start + 1
        if head_buf is not None and len(head_buf) > 0 and seg_sent >= expected_first and callable(head_capture_cb):
            head_capture_cb(bytes(head_buf))
            head_buf = None
        if seg_sent <= 0 or seg_sent < expected_first:
            return

        # 2) 按 offset 升序逐窗取出，按 256 KiB 分块回写客户端，每消费完 1 窗补发 1 窗（严格背压）
        while inflight:
            ws, we, task = inflight.popleft()
            current_task = task
            data = await task
            current_task = None
            if not data:
                break
            data_len = len(data)
            view = memoryview(data)
            for off in range(0, data_len, STREAM_CHUNK_SIZE):
                piece = bytes(view[off : off + STREAM_CHUNK_SIZE])
                total_sent += len(piece)
                yield piece
            del view, data
            if data_len < (we - ws + 1):
                break
            _refill()
    except asyncio.CancelledError:
        raise
    finally:
        if first_open:
            try:
                await first_resp.aclose()
            except Exception as close_exc:
                logger.debug("dl2 parallel close first_resp skipped: %s", close_exc)
        pending: list[asyncio.Task[bytes | None]] = []
        if current_task is not None and not current_task.done():
            pending.append(current_task)
        while inflight:
            _, _, t = inflight.popleft()
            if not t.done():
                pending.append(t)
        for t in pending:
            t.cancel()
        if pending:
            try:
                await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=2.0)
            except (asyncio.TimeoutError, asyncio.CancelledError) as clean_exc:
                logger.debug("dl2 parallel cancel wait ended: %s", clean_exc)
        _record_windowed_proxy_metrics(drive_key, total_sent)


_CORS_EXPOSE_HEADERS = "Content-Length, Content-Range, Accept-Ranges"


def _with_expose_headers(headers: dict[str, str]) -> dict[str, str]:
    if not any(k.lower() == "access-control-expose-headers" for k in headers):
        headers["Access-Control-Expose-Headers"] = _CORS_EXPOSE_HEADERS
    return headers


def _merge_headers_ci(dst: dict[str, str], src: dict[str, str] | None) -> dict[str, str]:
    """大小写不敏感合并响应头，消除 content-disposition 与 Content-Disposition 重复头。"""
    if not src:
        return dst
    existing_lower = {k.lower(): k for k in dst}
    for k, v in src.items():
        low = str(k).lower()
        prev_key = existing_lower.get(low)
        if prev_key is not None and prev_key != k:
            dst.pop(prev_key, None)
        dst[k] = v
        existing_lower[low] = k
    return dst


def _parse_bounded_client_range(range_header: str | None) -> tuple[int, int] | None:
    if not range_header:
        return None
    m = _REQ_RANGE_RE.match(range_header.strip())
    if not m or not m.group(1) or not m.group(2):
        return None
    s, e = int(m.group(1)), int(m.group(2))
    return (s, e) if (s >= 0 and e >= s) else None


def _parse_head_prefix_range(range_header: str | None, known_file_size: int) -> tuple[str, int, int] | None:
    """C-M1: 解析可用于 Tier-2 磁盘片头前缀命中的请求形态：
    - 无 Range -> ("full", 0, known_file_size - 1)
    - 开放式 Range: bytes=start- -> ("open", start, known_file_size - 1)
    - 有界 Range: bytes=start-end（含 <=8MiB 与 >8MiB）-> ("bounded", start, min(end, known_file_size - 1))
    """
    if known_file_size <= 0:
        return None
    raw = str(range_header or "").strip()
    if not raw:
        return "full", 0, known_file_size - 1
    m = _REQ_RANGE_RE.match(raw)
    if not m:
        return None
    s_raw, e_raw = m.group(1), m.group(2)
    if not s_raw:
        # 后缀范围 bytes=-N 不走片头前缀
        return None
    start = int(s_raw)
    if start < 0 or start >= known_file_size:
        return None
    if not e_raw:
        return "open", start, known_file_size - 1
    end = int(e_raw)
    if end < start:
        return None
    return "bounded", start, min(end, known_file_size - 1)


async def _proxy_windowed_stream_response(
    *,
    client: httpx.AsyncClient,
    drive_key: str,
    clean_path: str,
    fid: str = "",
    upstream_url: str,
    base_headers: dict[str, str],
    extra_headers: dict[str, str],
    range_mode: str,
    start: int,
    req_end: int | None,
    window_bytes: int,
    on_auth_error: Any = None,
    refresh_upstream: Callable[[], tuple[str, tuple[tuple[str, str], ...]]] | None = None,
    head_cache_limit: int = 0,
    head_cache_max_total_mb: int = 512,
    known_file_size: int = 0,
    preloaded_head_prefix: bytes | None = None,
) -> Response:
    """D-7 P0 核心：将无 Range / 开放式 Range / 超大 Range 改写为上游 8 MiB 有界窗口连续流式转发（支持 N 路并行预取）。"""
    cur_url = upstream_url
    cur_base_headers = dict(base_headers)
    refresh_lock = asyncio.Lock()
    refresh_attempt_epoch = 0
    last_refresh_ok = False
    refresh_failed_url = ""
    auth_error_reported_epoch = -1
    parallel = get_proxy_parallel()

    first_end = start + window_bytes - 1
    if req_end is not None:
        first_end = min(first_end, req_end)

    def _build_win_headers(s: int, e: int) -> dict[str, str]:
        h = dict(cur_base_headers)
        h["Range"] = f"bytes={s}-{e}"
        return h

    def _report_auth_error_once(epoch: int) -> None:
        nonlocal auth_error_reported_epoch
        if not callable(on_auth_error):
            return
        if auth_error_reported_epoch == epoch:
            return
        auth_error_reported_epoch = epoch
        on_auth_error()

    async def _open_segment(s: int, e: int, *, allow_refresh: bool = True) -> httpx.Response:
        nonlocal cur_url, cur_base_headers, refresh_attempt_epoch, last_refresh_ok, refresh_failed_url
        seen_attempt = refresh_attempt_epoch
        seen_url = cur_url
        resp: httpx.Response | None = await _send_with_safe_redirects(
            client,
            "GET",
            seen_url,
            headers=_build_win_headers(s, e),
            stream=True,
        )
        retry_resp: httpx.Response | None = None
        try:
            if resp.status_code in (401, 403, 412):
                if allow_refresh and callable(refresh_upstream):
                    refreshed_ok = False
                    try:
                        async with refresh_lock:
                            if refresh_attempt_epoch == seen_attempt and cur_url != refresh_failed_url:
                                try:
                                    new_url, new_hdrs = await asyncio.to_thread(refresh_upstream)
                                except Exception as refresh_exc:
                                    logger.warning(
                                        "dl2 windowed proxy refresh upstream failed drive=%s path=%s err=%s",
                                        drive_key,
                                        clean_path[:120],
                                        mask_url_credentials(str(refresh_exc)),
                                    )
                                    new_url, new_hdrs = "", ()
                                refresh_attempt_epoch += 1
                                if new_url:
                                    cur_url = new_url
                                    cur_base_headers = {k: v for k, v in new_hdrs if k and v}
                                    last_refresh_ok = True
                                    refresh_failed_url = ""
                                else:
                                    last_refresh_ok = False
                                    refresh_failed_url = cur_url
                            refreshed_ok = bool(last_refresh_ok and refresh_attempt_epoch > seen_attempt)
                        if refreshed_ok:
                            range_block_cache.record_refresh_retry(failed=False)
                            retry_resp = await _send_with_safe_redirects(
                                client,
                                "GET",
                                cur_url,
                                headers=_build_win_headers(s, e),
                                stream=True,
                            )
                            # v2.38.2 P1-3 + P2-2 (M-19): 新流建立后安全关闭旧流；关闭旧流异常绝不影响返回新流
                            old_resp = resp
                            resp = None
                            try:
                                await old_resp.aclose()
                            except Exception as close_old_exc:
                                logger.debug("dl2 windowed close old_resp skipped: %s", close_old_exc)
                            if retry_resp.status_code in (401, 403, 412):
                                _report_auth_error_once(refresh_attempt_epoch)
                            out_retry = retry_resp
                            retry_resp = None
                            return out_retry
                    except Exception as retry_exc:
                        if retry_resp is not None:
                            try:
                                await retry_resp.aclose()
                            except Exception as close_retry_exc:
                                logger.debug("dl2 windowed close retry_resp on error skipped: %s", close_retry_exc)
                            retry_resp = None
                        logger.warning(
                            "dl2 windowed proxy retry upstream failed drive=%s path=%s err=%s",
                            drive_key,
                            clean_path[:120],
                            mask_url_credentials(str(retry_exc)),
                        )
                        if resp is None:
                            raise
                _report_auth_error_once(refresh_attempt_epoch)
            if resp is None:
                raise RuntimeError("dl2 windowed proxy response unexpectedly closed")
            out_resp = resp
            resp = None
            return out_resp
        except BaseException:
            if retry_resp is not None:
                try:
                    await retry_resp.aclose()
                except Exception as close_exc:
                    logger.debug("dl2 windowed close retry_resp on abort skipped: %s", close_exc)
            if resp is not None:
                try:
                    await resp.aclose()
                except Exception as close_exc:
                    logger.debug("dl2 windowed close resp on abort skipped: %s", close_exc)
            raise

    # C-M1: 已命中部分磁盘片头前缀 [start, cached_end] -> 立即 0ms 吐出前缀，再从 cached_end + 1 起连上游续传剩余字节
    if preloaded_head_prefix and known_file_size > 0:
        target_end = (known_file_size - 1) if req_end is None else min(req_end, known_file_size - 1)
        cached_end = start + len(preloaded_head_prefix) - 1
        client_status = 200 if range_mode == "full" else 206
        client_total_len = known_file_size if range_mode == "full" else (target_end - start + 1)
        guessed_ct = guess_media_content_type(clean_path)
        prefix_headers: dict[str, str] = {
            "accept-ranges": "bytes",
            "content-type": guessed_ct,
            "content-length": str(client_total_len),
        }
        if client_status == 206:
            prefix_headers["content-range"] = f"bytes {start}-{target_end}/{known_file_size}"
        _merge_headers_ci(prefix_headers, extra_headers)
        prefix_headers["X-DL2-Mode"] = "proxy"
        prefix_headers["X-DL2-Range-Cache"] = "disk-head-prefix"
        prefix_headers["X-DL2-Window-MB"] = str(max(1, window_bytes // (1024 * 1024)))
        _with_expose_headers(prefix_headers)

        eff_head_cap_p = min(head_cache_limit, window_bytes) if (start == 0 and head_cache_limit > 0) else 0

        def _persist_upgraded_head(raw_head: bytes) -> None:
            if not raw_head:
                return
            from app.services import playback_accel

            playback_accel.put_head_chunk_async(
                clean_path,
                raw_head,
                max_total_mb=head_cache_max_total_mb,
                drive_key=drive_key,
                fid=fid,
                file_size=known_file_size,
            )

        async def _iter_prefix_then_upstream() -> AsyncIterator[bytes]:
            total_sent = 0
            active_resp: httpx.Response | None = None
            head_buf: bytearray | None = (
                bytearray(preloaded_head_prefix)
                if (eff_head_cap_p > len(preloaded_head_prefix))
                else None
            )
            try:
                # 1) 0ms 分块吐出磁盘片头前缀
                view = memoryview(preloaded_head_prefix)
                for off in range(0, len(preloaded_head_prefix), STREAM_CHUNK_SIZE):
                    piece = bytes(view[off : off + STREAM_CHUNK_SIZE])
                    total_sent += len(piece)
                    yield piece
                del view

                # 2) 从 cached_end + 1 起按窗口续传剩余字节（401/403/412 支持 _open_segment 单次换链重试）
                cursor = cached_end + 1
                while cursor <= target_end:
                    win_end = min(cursor + window_bytes - 1, target_end)
                    try:
                        seg_resp = await _open_segment(cursor, win_end, allow_refresh=True)
                    except asyncio.CancelledError:
                        raise
                    except Exception as seg_exc:
                        range_block_cache.record_upstream_connect_error()
                        logger.warning(
                            "dl2 disk-prefix tail connect failed drive=%s path=%s cursor=%s err=%s",
                            drive_key,
                            clean_path[:120],
                            cursor,
                            mask_url_credentials(str(seg_exc)),
                        )
                        break
                    active_resp = seg_resp
                    if seg_resp.status_code != 206:
                        if seg_resp.status_code >= 400:
                            range_block_cache.record_upstream_status(seg_resp.status_code)
                        logger.warning(
                            "dl2 disk-prefix tail status=%s drive=%s path=%s range=%s-%s",
                            seg_resp.status_code,
                            drive_key,
                            clean_path[:120],
                            cursor,
                            win_end,
                        )
                        await seg_resp.aclose()
                        active_resp = None
                        break
                    seg_cr = _parse_content_range(seg_resp.headers.get("content-range"))
                    if seg_cr is not None and seg_cr[0] != cursor:
                        logger.warning(
                            "dl2 disk-prefix tail content-range mismatch expected=%s got=%s drive=%s path=%s",
                            cursor,
                            seg_cr[0],
                            drive_key,
                            clean_path[:120],
                        )
                        await seg_resp.aclose()
                        active_resp = None
                        break

                    expected_seg_len = win_end - cursor + 1
                    remaining = expected_seg_len
                    seg_bytes = 0
                    try:
                        async for chunk in seg_resp.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE):
                            if not chunk:
                                continue
                            if len(chunk) > remaining:
                                out_chunk = chunk[:remaining]
                                if head_buf is not None and len(head_buf) < eff_head_cap_p:
                                    head_buf.extend(out_chunk[: eff_head_cap_p - len(head_buf)])
                                seg_bytes += len(out_chunk)
                                total_sent += len(out_chunk)
                                remaining = 0
                                yield out_chunk
                                break
                            if head_buf is not None and len(head_buf) < eff_head_cap_p:
                                head_buf.extend(chunk[: eff_head_cap_p - len(head_buf)])
                            seg_bytes += len(chunk)
                            total_sent += len(chunk)
                            remaining -= len(chunk)
                            yield chunk
                            if remaining <= 0:
                                break
                    finally:
                        await seg_resp.aclose()
                        active_resp = None

                    if seg_bytes <= 0:
                        break
                    cursor += seg_bytes
                    if head_buf is not None and (len(head_buf) >= eff_head_cap_p or cursor > target_end):
                        _persist_upgraded_head(bytes(head_buf))
                        head_buf = None
            except asyncio.CancelledError:
                raise
            finally:
                if active_resp is not None:
                    try:
                        await active_resp.aclose()
                    except Exception as close_exc:
                        logger.debug("dl2 disk-prefix close active_resp skipped: %s", close_exc)
                _record_windowed_proxy_metrics(drive_key, total_sent)

        return StreamingResponse(
            _iter_prefix_then_upstream(),
            status_code=client_status,
            headers=prefix_headers,
            media_type=prefix_headers.get("content-type"),
        )

    try:
        first_resp = await _open_segment(start, first_end, allow_refresh=True)
    except Exception as exc:
        range_block_cache.record_upstream_connect_error()
        logger.warning(
            "dl2 windowed proxy connect failed drive=%s path=%s err=%s",
            drive_key,
            clean_path[:120],
            mask_url_credentials(str(exc)),
        )
        return Response(status_code=502, content=b"upstream connect failed")

    # 越界 Range（如 bytes=total-）：原样返回 416
    if first_resp.status_code == 416:
        out_416: dict[str, str] = {}
        for h in ("content-range", "accept-ranges"):
            if h in first_resp.headers:
                out_416[h] = first_resp.headers[h]
        out_416.setdefault("accept-ranges", "bytes")
        _merge_headers_ci(out_416, extra_headers)
        out_416["X-DL2-Mode"] = "proxy"
        out_416["X-DL2-Range-Cache"] = "windowed"
        _with_expose_headers(out_416)
        await first_resp.aclose()
        return Response(status_code=416, headers=out_416)

    # 非 206（如上游错误 4xx/5xx，或上游不支持 Range 直接给 200）：降级直传
    parsed_cr = _parse_content_range(first_resp.headers.get("content-range")) if first_resp.status_code == 206 else None
    if parsed_cr is None:
        out_fallback: dict[str, str] = {}
        for h in _PASS_THROUGH_RESP_HEADERS:
            if h in first_resp.headers:
                out_fallback[h] = first_resp.headers[h]
        out_fallback.setdefault("accept-ranges", "bytes")
        _merge_headers_ci(out_fallback, extra_headers)
        out_fallback["X-DL2-Mode"] = "proxy"
        out_fallback["X-DL2-Range-Cache"] = "stream"
        _with_expose_headers(out_fallback)

        async def _iter_fallback() -> AsyncIterator[bytes]:
            sent = 0
            try:
                async for chunk in first_resp.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE):
                    if chunk:
                        sent += len(chunk)
                        yield chunk
            except asyncio.CancelledError:
                raise
            finally:
                range_block_cache.record_proxied(sent)
                await first_resp.aclose()

        return StreamingResponse(
            _iter_fallback(),
            status_code=first_resp.status_code,
            headers=out_fallback,
            media_type=out_fallback.get("content-type"),
        )

    r_start, r_end, total = parsed_cr
    if total <= 0 or start >= total:
        await first_resp.aclose()
        out_416 = {"accept-ranges": "bytes", "content-range": f"bytes */{total}"}
        _merge_headers_ci(out_416, extra_headers)
        return Response(status_code=416, headers=out_416)

    target_end = (total - 1) if req_end is None else min(req_end, total - 1)
    client_status = 200 if range_mode == "full" else 206
    client_total_len = (total if range_mode == "full" else (target_end - start + 1))

    out_headers: dict[str, str] = {}
    for h in ("content-type", "etag", "last-modified", "content-disposition"):
        if h in first_resp.headers:
            out_headers[h] = first_resp.headers[h]
    out_headers["accept-ranges"] = "bytes"
    out_headers["content-length"] = str(client_total_len)
    if client_status == 206:
        out_headers["content-range"] = f"bytes {start}-{target_end}/{total}"
    _merge_headers_ci(out_headers, extra_headers)
    out_headers["X-DL2-Mode"] = "proxy"
    out_headers["X-DL2-Range-Cache"] = "windowed"
    out_headers["X-DL2-Window-MB"] = str(max(1, window_bytes // (1024 * 1024)))
    _with_expose_headers(out_headers)

    eff_head_cap = min(head_cache_limit, window_bytes) if (r_start == 0 and head_cache_limit > 0 and total > 0) else 0

    def _persist_head_async(raw_head: bytes) -> None:
        if not raw_head:
            return
        from app.services import playback_accel

        playback_accel.put_head_chunk_async(
            clean_path,
            raw_head,
            max_total_mb=head_cache_max_total_mb,
            drive_key=drive_key,
            fid=fid,
            file_size=total,
        )

    if parallel > 1 and r_end < target_end:
        out_headers["X-DL2-Parallel"] = str(parallel)
        return StreamingResponse(
            _iter_parallel_windowed_segments(
                first_resp=first_resp,
                r_start=r_start,
                r_end=r_end,
                target_end=target_end,
                window_bytes=window_bytes,
                parallel=parallel,
                open_segment=_open_segment,
                drive_key=drive_key,
                clean_path=clean_path,
                head_capture_cb=_persist_head_async if eff_head_cap > 0 else None,
                head_capture_limit=eff_head_cap,
            ),
            status_code=client_status,
            headers=out_headers,
            media_type=out_headers.get("content-type"),
        )

    async def _iter_windowed() -> AsyncIterator[bytes]:
        total_sent = 0
        active_resp: httpx.Response | None = first_resp
        cursor = r_start
        head_buf = bytearray() if eff_head_cap > 0 else None
        try:
            # 1) 流式输出首段（已在握手阶段拿到响应头，零额外 RTT、零整段缓冲）
            seg_sent = 0
            try:
                async for chunk in first_resp.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE):
                    if chunk:
                        if head_buf is not None and len(head_buf) < eff_head_cap:
                            remain = eff_head_cap - len(head_buf)
                            head_buf.extend(chunk[:remain])
                        seg_sent += len(chunk)
                        total_sent += len(chunk)
                        yield chunk
            finally:
                await first_resp.aclose()
                active_resp = None

            expected_first = (r_end - r_start + 1)
            cursor = r_start + seg_sent
            if head_buf is not None and len(head_buf) > 0 and seg_sent >= expected_first:
                _persist_head_async(bytes(head_buf))
                head_buf = None
            if seg_sent <= 0 or seg_sent < expected_first:
                return

            # 2) 连续拉取后续 8 MiB 有界窗口（段间零 sleep，客户端断开立即中止并释放连接）
            while cursor <= target_end:
                win_end = min(cursor + window_bytes - 1, target_end)
                try:
                    seg_resp = await _open_segment(cursor, win_end, allow_refresh=True)
                except asyncio.CancelledError:
                    raise
                except Exception as seg_exc:
                    logger.warning(
                        "dl2 windowed segment connect failed drive=%s path=%s cursor=%s err=%s",
                        drive_key,
                        clean_path[:120],
                        cursor,
                        mask_url_credentials(str(seg_exc)),
                    )
                    break
                active_resp = seg_resp
                expected_statuses = (206,) if cursor > 0 else (200, 206)
                if seg_resp.status_code not in expected_statuses:
                    logger.warning(
                        "dl2 windowed segment status=%s drive=%s path=%s range=%s-%s",
                        seg_resp.status_code,
                        drive_key,
                        clean_path[:120],
                        cursor,
                        win_end,
                    )
                    await seg_resp.aclose()
                    active_resp = None
                    break

                if seg_resp.status_code == 206:
                    seg_cr = _parse_content_range(seg_resp.headers.get("content-range"))
                    if seg_cr is not None and seg_cr[0] != cursor:
                        logger.warning(
                            "dl2 windowed content-range start mismatch expected=%s got=%s drive=%s path=%s",
                            cursor,
                            seg_cr[0],
                            drive_key,
                            clean_path[:120],
                        )
                        await seg_resp.aclose()
                        active_resp = None
                        break

                expected_seg_len = win_end - cursor + 1
                remaining = expected_seg_len
                seg_bytes = 0
                try:
                    async for chunk in seg_resp.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE):
                        if not chunk:
                            continue
                        if len(chunk) > remaining:
                            out_chunk = chunk[:remaining]
                            seg_bytes += len(out_chunk)
                            total_sent += len(out_chunk)
                            remaining = 0
                            yield out_chunk
                            break
                        seg_bytes += len(chunk)
                        total_sent += len(chunk)
                        remaining -= len(chunk)
                        yield chunk
                        if remaining <= 0:
                            break
                finally:
                    await seg_resp.aclose()
                    active_resp = None

                if seg_bytes <= 0:
                    break
                cursor += seg_bytes
        except asyncio.CancelledError:
            raise
        finally:
            if active_resp is not None:
                try:
                    await active_resp.aclose()
                except Exception as close_exc:
                    logger.debug("dl2 windowed close active_resp skipped: %s", close_exc)
            _record_windowed_proxy_metrics(drive_key, total_sent)

    return StreamingResponse(
        _iter_windowed(),
        status_code=client_status,
        headers=out_headers,
        media_type=out_headers.get("content-type"),
    )


async def proxy_stream_response(
    request: Request,
    *,
    drive_key: str,
    clean_path: str,
    fid: str,
    upstream_url: str,
    upstream_headers: tuple[tuple[str, str], ...],
    extra_headers: dict[str, str],
    is_head: bool,
    account_id: int = 0,
    file_size: int | None = None,
    on_auth_error: Any = None,
    refresh_upstream: Callable[[], tuple[str, tuple[tuple[str, str], ...]]] | None = None,
    proxy_url: str = "",
) -> Response:
    """将上游网盘直链以零缓冲流式转发给客户端，自动命中片头片尾快缓并对无界/大区间启用 8 MiB 有界窗口循环。"""
    req_range = str(request.headers.get("range") or "").strip()
    req_if_range = str(request.headers.get("if-range") or "").strip()

    # 1) Tier 1: 内存片头 2 MiB / 片尾 1 MiB 小块 206 快缓命中（1 ms 内存直出，纳入 account_id 防多号/无 fid 碰撞）
    cache_key: tuple[Any, ...] | None = None
    eff_fid = str(fid or "").strip()
    if eff_fid.lower() == "unknown":
        eff_fid = ""
    if not is_head and req_range and _is_small_head_or_tail_request(req_range):
        cache_key = (drive_key, int(account_id or 0), eff_fid or clean_path, req_range)
        cached = range_block_cache.get(cache_key)
        if cached is not None:
            resp_headers = dict(cached.headers)
            _merge_headers_ci(resp_headers, extra_headers)
            resp_headers["X-DL2-Mode"] = "proxy"
            resp_headers["X-DL2-Range-Cache"] = "hit"
            _with_expose_headers(resp_headers)
            return Response(content=cached.body, status_code=cached.status_code, headers=resp_headers)

    # 1.5) Tier 2: playback_accel (drive_key, fid, size) 绑定磁盘片头前缀统一入口（覆盖 full / bytes=0- / 跨边界有界 Range）
    from app.services import playback_accel

    accel_cfg = await playback_accel.get_cached_accel_config_async()
    head_cache_enabled = bool(accel_cfg.get("head_cache_enabled", True))
    head_cache_limit = int(accel_cfg.get("head_cache_mb_per_file") or 16) * 1024 * 1024
    head_cache_max_total_mb = int(accel_cfg.get("head_cache_max_total_mb") or 512)
    known_file_size = int(file_size or 0)
    base_headers: dict[str, str] = {k: v for k, v in upstream_headers if k and v}
    client = _get_async_client_for_proxy(proxy_url)

    if not is_head and head_cache_enabled and known_file_size > 0:
        parsed_head = _parse_head_prefix_range(req_range, known_file_size)
        if parsed_head is not None:
            h_mode, h_start, h_eff_end = parsed_head
            if h_start < head_cache_limit:
                disk_prefix = await asyncio.to_thread(
                    playback_accel.get_head_chunk_prefix,
                    clean_path,
                    h_start,
                    h_eff_end,
                    drive_key=drive_key,
                    fid=eff_fid,
                    file_size=known_file_size,
                )
                if disk_prefix is not None:
                    need_len = h_eff_end - h_start + 1
                    if len(disk_prefix) >= need_len:
                        # 完整命中：0ms 直接返回完整 Response（full -> 200 无 Content-Range；open/bounded -> 206）
                        guessed_ct = guess_media_content_type(clean_path)
                        disk_status = 200 if h_mode == "full" else 206
                        disk_headers = {
                            "accept-ranges": "bytes",
                            "content-type": guessed_ct,
                            "content-length": str(len(disk_prefix)),
                        }
                        if disk_status == 206:
                            disk_headers["content-range"] = f"bytes {h_start}-{h_eff_end}/{known_file_size}"
                        _merge_headers_ci(disk_headers, extra_headers)
                        disk_headers["X-DL2-Mode"] = "proxy"
                        disk_headers["X-DL2-Range-Cache"] = "disk-head-hit"
                        _with_expose_headers(disk_headers)
                        return Response(content=disk_prefix, status_code=disk_status, headers=disk_headers)
                    # 部分前缀命中（如 bytes=0- 或 bytes=0-4194303 命中 2 MiB 预热头）：0ms 吐前缀再从 cached_end+1 续传上游
                    return await _proxy_windowed_stream_response(
                        client=client,
                        drive_key=drive_key,
                        clean_path=clean_path,
                        fid=eff_fid,
                        upstream_url=upstream_url,
                        base_headers=base_headers,
                        extra_headers=extra_headers,
                        range_mode=h_mode,
                        start=h_start,
                        req_end=None if h_mode in ("full", "open") else h_eff_end,
                        window_bytes=max(1024 * 1024, get_proxy_window_bytes()),
                        on_auth_error=on_auth_error,
                        refresh_upstream=refresh_upstream,
                        head_cache_limit=head_cache_limit,
                        head_cache_max_total_mb=head_cache_max_total_mb,
                        known_file_size=known_file_size,
                        preloaded_head_prefix=disk_prefix,
                    )

    # 2) HEAD 请求：优先用已知元数据直出 200（免疫 UC/夸克等阿里系 CDN 拒绝 HEAD 返回 403/502），
    #    未知大小或带 Range 时先试上游 HEAD，遇 >=400/异常自动回退 1 字节 GET Range: bytes=0-0 探测总大小。
    if is_head:
        guessed_ct = guess_media_content_type(clean_path)
        known_size = int(file_size or 0)
        if known_size > 0 and not req_range:
            out_headers = {
                "accept-ranges": "bytes",
                "content-length": str(known_size),
                "content-type": guessed_ct,
            }
            _merge_headers_ci(out_headers, extra_headers)
            out_headers["X-DL2-Mode"] = "proxy"
            out_headers["X-DL2-Range-Cache"] = "meta"
            _with_expose_headers(out_headers)
            return Response(status_code=200, headers=out_headers)

        send_headers = dict(base_headers)
        if req_range:
            send_headers["Range"] = req_range
        if req_if_range:
            send_headers["If-Range"] = req_if_range
        up_resp = None
        head_exc: Exception | None = None
        try:
            up_resp = await _send_with_safe_redirects(
                client,
                "HEAD",
                upstream_url,
                headers=send_headers,
                stream=False,
            )
        except Exception as exc:
            head_exc = exc

        if up_resp is not None and up_resp.status_code < 400:
            out_headers = {}
            for h in _PASS_THROUGH_RESP_HEADERS:
                if h in up_resp.headers:
                    out_headers[h] = up_resp.headers[h]
            out_headers.setdefault("accept-ranges", "bytes")
            out_headers.setdefault("content-type", guessed_ct)
            _merge_headers_ci(out_headers, extra_headers)
            out_headers["X-DL2-Mode"] = "proxy"
            out_headers["X-DL2-Range-Cache"] = "bypass"
            _with_expose_headers(out_headers)
            return Response(status_code=up_resp.status_code, headers=out_headers)

        # 上游拒绝 HEAD（如 UC CDN 返 502/403/405）或网络失败 → 回退 1 字节 GET Range 探测（401/403/412 支持单次刷链重试）
        probe_url = upstream_url
        probe_base = dict(base_headers)
        probe_status = up_resp.status_code if up_resp is not None else 502
        for attempt in range(2):
            probe_headers = dict(probe_base)
            probe_headers["Range"] = req_range or "bytes=0-0"
            if req_if_range:
                probe_headers["If-Range"] = req_if_range
            try:
                if callable(getattr(client, "build_request", None)) and callable(getattr(client, "send", None)):
                    probe_resp = await _send_with_safe_redirects(
                        client,
                        "GET",
                        probe_url,
                        headers=probe_headers,
                        stream=True,
                    )
                    try:
                        probe_status = probe_resp.status_code
                        if probe_status in (200, 206):
                            out_headers = {}
                            for h in _PASS_THROUGH_RESP_HEADERS:
                                if h in probe_resp.headers:
                                    out_headers[h] = probe_resp.headers[h]
                            if not req_range:
                                parsed_cr = _parse_content_range(probe_resp.headers.get("content-range"))
                                if parsed_cr is not None and parsed_cr[2] > 0:
                                    out_headers["content-length"] = str(parsed_cr[2])
                                    out_headers.pop("content-range", None)
                                elif known_size > 0:
                                    out_headers["content-length"] = str(known_size)
                                    out_headers.pop("content-range", None)
                                final_status = 200
                            else:
                                final_status = probe_status
                            out_headers.setdefault("accept-ranges", "bytes")
                            out_headers.setdefault("content-type", guessed_ct)
                            _merge_headers_ci(out_headers, extra_headers)
                            out_headers["X-DL2-Mode"] = "proxy"
                            out_headers["X-DL2-Range-Cache"] = "head_fallback"
                            _with_expose_headers(out_headers)
                            range_block_cache.record_head_fallback()
                            return Response(status_code=final_status, headers=out_headers)
                    finally:
                        if callable(getattr(probe_resp, "aclose", None)):
                            await probe_resp.aclose()
                else:
                    validate_outbound_url(
                        probe_url,
                        allow_private_networks=False,
                        allow_loopback=False,
                        resolve_dns=False,
                    )
                    async with client.stream("GET", probe_url, headers=probe_headers) as probe_resp:
                        probe_status = probe_resp.status_code
                        if probe_status in (200, 206):
                            out_headers = {}
                            for h in _PASS_THROUGH_RESP_HEADERS:
                                if h in probe_resp.headers:
                                    out_headers[h] = probe_resp.headers[h]
                            if not req_range:
                                parsed_cr = _parse_content_range(probe_resp.headers.get("content-range"))
                                if parsed_cr is not None and parsed_cr[2] > 0:
                                    out_headers["content-length"] = str(parsed_cr[2])
                                    out_headers.pop("content-range", None)
                                elif known_size > 0:
                                    out_headers["content-length"] = str(known_size)
                                    out_headers.pop("content-range", None)
                                final_status = 200
                            else:
                                final_status = probe_status
                            out_headers.setdefault("accept-ranges", "bytes")
                            out_headers.setdefault("content-type", guessed_ct)
                            _merge_headers_ci(out_headers, extra_headers)
                            out_headers["X-DL2-Mode"] = "proxy"
                            out_headers["X-DL2-Range-Cache"] = "head_fallback"
                            _with_expose_headers(out_headers)
                            range_block_cache.record_head_fallback()
                            return Response(status_code=final_status, headers=out_headers)
            except Exception as probe_exc:
                range_block_cache.record_upstream_connect_error()
                logger.warning(
                    "dl2 proxy HEAD+fallback failed drive=%s path=%s head_err=%s probe_err=%s",
                    drive_key,
                    clean_path[:120],
                    mask_url_credentials(str(head_exc)) if head_exc else (up_resp.status_code if up_resp is not None else None),
                    mask_url_credentials(str(probe_exc)),
                )
                return Response(status_code=502, content=b"upstream head failed")

            if attempt == 0 and probe_status in (401, 403, 412) and callable(refresh_upstream):
                try:
                    new_url, new_hdrs = await asyncio.to_thread(refresh_upstream)
                    if new_url:
                        probe_url = new_url
                        probe_base = {k: v for k, v in new_hdrs if k and v}
                        continue
                except Exception as refresh_exc:
                    logger.warning(
                        "dl2 proxy HEAD fallback refresh failed drive=%s path=%s err=%s",
                        drive_key,
                        clean_path[:120],
                        mask_url_credentials(str(refresh_exc)),
                    )
            break

        if probe_status >= 400:
            range_block_cache.record_upstream_status(probe_status)
        if probe_status in (401, 403, 412) and callable(on_auth_error):
            on_auth_error()
        out_headers = dict(extra_headers)
        out_headers["X-DL2-Mode"] = "proxy"
        out_headers["X-DL2-Range-Cache"] = "bypass"
        return Response(status_code=probe_status, headers=out_headers)

    # 3) Tier 3 / D-7 P0: 无 Range / 开放式 Range (bytes=N-) / 超大区间 (>8 MiB) → 上游有界窗口循环并异步落盘片头
    window_bytes = get_proxy_window_bytes()
    range_mode, r_start, r_end = parse_client_range_for_windowing(req_range, window_bytes)
    if range_mode in ("full", "open", "bounded_large"):
        return await _proxy_windowed_stream_response(
            client=client,
            drive_key=drive_key,
            clean_path=clean_path,
            fid=eff_fid,
            upstream_url=upstream_url,
            base_headers=base_headers,
            extra_headers=extra_headers,
            range_mode=range_mode,
            start=r_start,
            req_end=r_end,
            window_bytes=window_bytes,
            on_auth_error=on_auth_error,
            refresh_upstream=refresh_upstream,
            head_cache_limit=head_cache_limit if head_cache_enabled else 0,
            head_cache_max_total_mb=head_cache_max_total_mb,
        )

    # 4) 小有界区间（<= 8 MiB，如 0-8388607、片头/片尾探测、后缀范围）直接单次拉取（遇 401/403/412 支持单次刷链重试）
    send_headers = dict(base_headers)
    if req_range:
        send_headers["Range"] = req_range
    if req_if_range:
        send_headers["If-Range"] = req_if_range

    try:
        up_resp = await _send_with_safe_redirects(
            client,
            "GET",
            upstream_url,
            headers=send_headers,
            stream=True,
        )
    except Exception as exc:
        range_block_cache.record_upstream_connect_error()
        logger.warning(
            "dl2 proxy GET connect failed drive=%s path=%s err=%s",
            drive_key,
            clean_path[:120],
            mask_url_credentials(str(exc)),
        )
        return Response(status_code=502, content=b"upstream connect failed")

    if up_resp.status_code in (401, 403, 412) and callable(refresh_upstream):
        try:
            new_url, new_hdrs = await asyncio.to_thread(refresh_upstream)
            if new_url:
                range_block_cache.record_refresh_retry(failed=False)
                retry_hdrs = {k: v for k, v in new_hdrs if k and v}
                if req_range:
                    retry_hdrs["Range"] = req_range
                if req_if_range:
                    retry_hdrs["If-Range"] = req_if_range
                retry_resp = await _send_with_safe_redirects(
                    client,
                    "GET",
                    new_url,
                    headers=retry_hdrs,
                    stream=True,
                )
                # v2.38.2 P1-3: 新流成功建连后再关闭旧流，确保后续读取绝不会踩到已关流
                await up_resp.aclose()
                up_resp = retry_resp
        except Exception as refresh_exc:
            range_block_cache.record_refresh_retry(failed=True)
            logger.warning(
                "dl2 proxy small-range refresh failed drive=%s path=%s err=%s",
                drive_key,
                clean_path[:120],
                mask_url_credentials(str(refresh_exc)),
            )

    if up_resp.status_code >= 400:
        range_block_cache.record_upstream_status(up_resp.status_code)
    if up_resp.status_code in (401, 403, 412) and callable(on_auth_error):
        on_auth_error()

    out_headers = {}
    for h in _PASS_THROUGH_RESP_HEADERS:
        if h in up_resp.headers:
            out_headers[h] = up_resp.headers[h]
    out_headers.setdefault("accept-ranges", "bytes")
    _merge_headers_ci(out_headers, extra_headers)
    out_headers["X-DL2-Mode"] = "proxy"
    _with_expose_headers(out_headers)

    # 小块片头/片尾 206 响应：一次读入内存（<=2 MiB），写入快缓（及片头磁盘缓存）后直接返回
    cl_raw = str(up_resp.headers.get("content-length") or "").strip()
    cl_int = int(cl_raw) if cl_raw.isdigit() else 0
    cr_raw = up_resp.headers.get("content-range")
    if (
        cache_key is not None
        and up_resp.status_code == 206
        and is_head_or_tail_range(cr_raw, cl_int)
    ):
        try:
            body = await up_resp.aread()
        finally:
            await up_resp.aclose()
        range_block_cache.record_proxied(len(body))
        cache_headers = {k: v for k, v in out_headers.items() if k.lower() in _PASS_THROUGH_RESP_HEADERS}
        range_block_cache.set(
            cache_key,
            _CachedRangeChunk(
                status_code=206,
                body=body,
                headers=cache_headers,
                expires_at=time.monotonic() + 600.0,
            ),
        )
        parsed_small_cr = _parse_content_range(cr_raw)
        if (
            head_cache_enabled
            and parsed_small_cr is not None
            and parsed_small_cr[0] == 0
            and parsed_small_cr[2] > 0
            and body
        ):
            playback_accel.put_head_chunk_async(
                clean_path,
                body[:head_cache_limit],
                max_total_mb=head_cache_max_total_mb,
                drive_key=drive_key,
                fid=eff_fid,
                file_size=parsed_small_cr[2],
            )
        out_headers["X-DL2-Range-Cache"] = "stored"
        return Response(content=body, status_code=206, headers=out_headers)

    out_headers["X-DL2-Range-Cache"] = "stream"

    async def _iter_stream() -> AsyncIterator[bytes]:
        sent = 0
        try:
            async for chunk in up_resp.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE):
                if chunk:
                    sent += len(chunk)
                    yield chunk
        except asyncio.CancelledError:
            raise
        finally:
            range_block_cache.record_proxied(sent)
            await up_resp.aclose()

    return StreamingResponse(
        _iter_stream(),
        status_code=up_resp.status_code,
        headers=out_headers,
        media_type=out_headers.get("content-type"),
    )
