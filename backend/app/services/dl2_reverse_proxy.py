"""v2.33.0 / v2.45.1: 可选纯 Python 播放器反代 302 插件（默认关闭、零开销、复用现有 `proxy_targets` 配置 UI）。

设计原则：
1. 默认关闭（`REVERSE_PROXY_302_ENABLED=0`），不监听额外端口、不启动后台线程、零内存/CPU 占用；
2. 用户显式开启 `REVERSE_PROXY_302_ENABLED=1` 且在「302 设置 → 反代设置」配置 `proxy_targets` 后，
   自动在独立 asyncio 守护线程中为每个目标启动轻量 ASGI 反向代理（复用 `httpx.AsyncClient` 长连接池）；
3. 支持内网 CIDR 直连旁路（命中内网网段时不做 302 劫持），并兼容 Lucky / Nginx / FRP 前置反代的
   `X-Forwarded-For` / `X-Real-IP` 真实外网 IP 识别；
4. 对外网 Emby / Jellyfin 播放自动完成两步透明 302 闭环：
   - **PlaybackInfo 改写**（`/Items/{id}/PlaybackInfo`）：将 `.strm` 媒体的内网直连改写为走本反代
     `/Videos/{id}/stream`（`SupportsDirectPlay=False`、`SupportsDirectStream=True`），使 `.strm` 文件
     可继续保持内网 IP 不变；
   - **流接口 302 劫持**（`/Videos/{id}/stream`、`/Items/{id}/Download`）：结合 `strm_path_map` 路径映射
     读取 `.strm` 指向的自研 `/dl2/`（或 `/dl/`）路径，命中真 302 驱动直接 `307` 重定向到网盘 CDN，
     否则透传或走流式代理。
"""

from __future__ import annotations

from collections import OrderedDict
import asyncio
import hashlib
import inspect
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import socket
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect
import uvicorn

logger = logging.getLogger(__name__)

_EMBY_STREAM_RE = re.compile(
    r"^(?:/emby|/jellyfin)?/(?:Videos|Items)/([^/]+)/(?:stream(?:\.[^/]+)?|original(?:\.[^/]+)?|Download|File)$",
    re.IGNORECASE,
)
_EMBY_PLAYBACK_INFO_RE = re.compile(
    r"^(?:/emby|/jellyfin)?/Items/([^/]+)/PlaybackInfo$",
    re.IGNORECASE,
)
_VALID_VIDEO_EXTS = frozenset({
    ".mkv", ".mp4", ".m4v", ".ts", ".m2ts", ".avi", ".mov",
    ".webm", ".flv", ".wmv", ".mpg", ".mpeg", ".rmvb", ".rm", ".iso",
})
_NON_CORS_CDN_DRIVES = frozenset({"115", "189", "139", "quark", "uc", "guangya", "aliyun", "123"})
_NATIVE_PLAYER_UA_TOKENS = (
    "infuse", "vidhub", "senplayer", "fileball", "afusekt", "kodi",
    "vlc", "mpv", "lavf", "ffmpeg", "exoplayer", "dalvik", "potplayer",
    "iina", "nplayer", "emby/", "jellyfin/", "cfnetwork", "darwin",
)
_AUTH_KV_RE = re.compile(r'([A-Za-z0-9_]+)="([^"]*)"')
_WS_SKIP_HEADERS = frozenset({
    "host", "connection", "upgrade", "sec-websocket-key", "sec-websocket-version",
    "sec-websocket-extensions", "sec-websocket-protocol", "content-length",
})
_STRM_DL_RE = re.compile(r"/dl2?/([^/]+)/([^?#]+)")
_REQ_HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
})
# httpx 默认自动解压 gzip/deflate/br，转发压缩响应时必须同步剥离 content-encoding 与 content-length；
# 未压缩的 HEAD / 206 透传响应则保留 Content-Length（仅剥离 _RESP_UNCOMPRESSED_HOP_BY_HOP）。
_HOP_BY_HOP = _REQ_HOP_BY_HOP | frozenset({"content-encoding"})
_RESP_UNCOMPRESSED_HOP_BY_HOP = _HOP_BY_HOP - frozenset({"content-length"})
RESERVED_PORTS = frozenset({5115, 8000, 8001})
_RESERVED_PORTS = RESERVED_PORTS
MAX_REVERSE_PROXY_BODY_BYTES = 50 * 1024 * 1024  # 50 MiB 请求体上限，防止大 POST OOM
MAX_PLAYBACK_INFO_REWRITE_BYTES = 10 * 1024 * 1024  # 10 MiB PlaybackInfo JSON 缓冲上限

_STATE_LOCK = threading.RLock()
_LOOP: asyncio.AbstractEventLoop | None = None
_THREAD: threading.Thread | None = None
_SERVERS: dict[int, dict[str, Any]] = {}
_LAST_ERROR: str = ""
_LAST_ERROR_TRANSIENT: bool = False


_REAL_STREAM_UA_LOCK = threading.Lock()
_REAL_STREAM_UA_LRU: OrderedDict[tuple[str, str], tuple[float, str]] = OrderedDict()
_REAL_STREAM_UA_MAX = 512
_REAL_STREAM_UA_TTL = 6.0 * 3600.0  # 6 小时有界 LRU

_PB_PREWARM_LOCK = threading.Lock()
_PB_PREWARM_RECENT: OrderedDict[tuple[str, str, str], float] = OrderedDict()
_PB_PREWARM_MAX = 1024
_PB_PREWARM_DEBOUNCE_SECONDS = 30.0

_PB_SOURCE_CACHE_EPOCH_LOCK = threading.Lock()
_PB_SOURCE_CACHE_EPOCH = 0


def _get_pb_source_cache_epoch() -> int:
    with _PB_SOURCE_CACHE_EPOCH_LOCK:
        return _PB_SOURCE_CACHE_EPOCH


def clear_pb_source_cache() -> None:
    """使所有活跃反代实例的 PlaybackInfo 0-RTT 热缓存立即失效（供播放热失效调用）。"""
    global _PB_SOURCE_CACHE_EPOCH
    with _PB_SOURCE_CACHE_EPOCH_LOCK:
        _PB_SOURCE_CACHE_EPOCH += 1


def has_reverse_proxy_error() -> bool:
    """只读检查反代最近一次加载/监听是否残留错误（供诊断与自愈判断）。"""
    with _STATE_LOCK:
        return bool(str(_LAST_ERROR or "").strip())


def is_reverse_proxy_transient_error() -> bool:
    """R3-4: 仅当无运行中监听且最近错误为冷启/读库暂态错误时返回 True，避免自愈踢断健康端口或无限重试配置错误。"""
    st = get_reverse_proxy_status()
    if not st.get("enabled") or st.get("running"):
        return False
    err = str(st.get("last_error") or "").strip()
    if not err:
        return False
    with _STATE_LOCK:
        if _LAST_ERROR_TRANSIENT:
            return True
    return err.startswith("读取反代配置失败")


def remember_real_stream_ua(client_ip: str, device_key: str, user_agent: str) -> None:
    """按 (client_ip, device_id_or_client) 记忆非探针真实拉流 UA（maxsize=512, ttl=6h），赋能 115 抢跑预热。"""
    ua = str(user_agent or "").strip()
    if not ua:
        return
    from app.extensions.runtime.drive_op import is_media_scanner_probe_ua

    if is_media_scanner_probe_ua(ua):
        return
    ip_norm = str(client_ip or "").strip()
    dev_norm = str(device_key or "").strip().lower()
    if not ip_norm and not dev_norm:
        return
    now_m = time.monotonic()
    with _REAL_STREAM_UA_LOCK:
        for key in ((ip_norm, dev_norm), (ip_norm, "")):
            if not key[0] and not key[1]:
                continue
            _REAL_STREAM_UA_LRU[key] = (now_m + _REAL_STREAM_UA_TTL, ua)
            _REAL_STREAM_UA_LRU.move_to_end(key)
        while len(_REAL_STREAM_UA_LRU) > _REAL_STREAM_UA_MAX:
            _REAL_STREAM_UA_LRU.popitem(last=False)


def get_remembered_stream_ua(client_ip: str, device_key: str = "") -> str:
    ip_norm = str(client_ip or "").strip()
    dev_norm = str(device_key or "").strip().lower()
    now_m = time.monotonic()
    with _REAL_STREAM_UA_LOCK:
        for key in ((ip_norm, dev_norm), (ip_norm, "")):
            ent = _REAL_STREAM_UA_LRU.get(key)
            if ent is None:
                continue
            exp_m, ua = ent
            if now_m < exp_m and ua:
                _REAL_STREAM_UA_LRU.move_to_end(key)
                return ua
            _REAL_STREAM_UA_LRU.pop(key, None)
    return ""


def clear_reverse_proxy_runtime_caches() -> None:
    with _REAL_STREAM_UA_LOCK:
        _REAL_STREAM_UA_LRU.clear()
    with _PB_PREWARM_LOCK:
        _PB_PREWARM_RECENT.clear()
    clear_pb_source_cache()


def get_reverse_proxy_env_mode() -> str:
    """解析 REVERSE_PROXY_302_ENABLED 环境变量：默认 auto，仅显式设 0/false/no/off 强制关闭。"""
    raw = str(os.environ.get("REVERSE_PROXY_302_ENABLED", "auto") or "auto").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return "off"
    if raw in {"1", "true", "yes", "on"}:
        return "on"
    return "auto"


def is_reverse_proxy_enabled() -> bool:
    return get_reverse_proxy_env_mode() != "off"


def _parse_cidrs(raw_list: list[str] | None) -> list[Any]:
    nets = []
    for raw in raw_list or []:
        text = str(raw or "").strip()
        if not text:
            continue
        try:
            nets.append(ipaddress.ip_network(text, strict=False))
        except ValueError as exc:
            logger.debug("reverse_proxy skip invalid cidr=%s: %s", text, exc)
    return nets


def _parse_ip(raw_ip: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    text = str(raw_ip or "").strip()
    if not text:
        return None
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1].strip()
    try:
        addr = ipaddress.ip_address(text)
    except ValueError as exc:
        logger.debug("reverse_proxy invalid client_ip=%s: %s", raw_ip, exc)
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def is_client_intranet(client_ip: str, networks: list[Any]) -> bool:
    if not client_ip or not networks:
        return False
    addr = _parse_ip(client_ip)
    if addr is None:
        return False
    return any(addr in net for net in networks)


def _is_local_or_private_forwarder(peer_ip: str, networks: list[Any]) -> bool:
    """判断直连 TCP 对端是否为局域网/本机前置反代（如 Lucky / Nginx / Caddy / FRP）。"""
    if not peer_ip:
        return False
    if is_client_intranet(peer_ip, networks):
        return True
    addr = _parse_ip(peer_ip)
    if addr is None:
        return False
    return bool(addr.is_loopback or addr.is_private or addr.is_link_local)


def resolve_proxy_client_ip(request: Request, networks: list[Any]) -> str:
    """解析经 Lucky / Nginx / FRP 前置反代后的真实客户端 IP。

    仅当直连 TCP 对端位于内网/回环网段时采信 `X-Forwarded-For` / `X-Real-IP`，
    避免公网直连请求伪造 XFF 绕过内网判断。
    """
    peer = (request.client.host if request.client else "") or ""
    if not _is_local_or_private_forwarder(peer, networks):
        return peer

    xff = str(request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        valid_hops: list[str] = []
        for raw_hop in xff.split(","):
            hop = raw_hop.strip()
            if _parse_ip(hop) is not None:
                valid_hops.append(hop)
        if valid_hops:
            # 从右向左取第一个非内网/非回环的真实外网客户端 IP
            for hop in reversed(valid_hops):
                if networks:
                    if not is_client_intranet(hop, networks):
                        return hop
                else:
                    addr = _parse_ip(hop)
                    if addr is not None and not (addr.is_loopback or addr.is_private or addr.is_link_local):
                        return hop
            # 全部跃点均为内网（例如局域网设备走 Lucky 访问）时，返回最左侧客户端 IP
            return valid_hops[0]

    xri = str(request.headers.get("x-real-ip") or "").strip()
    if xri and _parse_ip(xri) is not None:
        return xri
    return peer


def _norm_posix_prefix(raw: str) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return ""
    if text != "/":
        text = text.rstrip("/")
    return text


def parse_strm_path_map(raw: Any) -> list[tuple[str, str]]:
    """解析 Emby/Jellyfin 容器路径 → 本容器 STRM 路径映射规则。

    支持格式：
    - 多行文本：`/media/strm => /strm`（兼容 `=>`、`->`、`=`，忽略空行与 `#` 注释）
    - dict：`{"/media/strm": "/strm"}`
    - list[tuple[str, str]]
    返回按源前缀长度降序排列的映射列表（最长前缀优先）。
    """
    pairs: list[tuple[str, str]] = []
    if not raw:
        return pairs
    if isinstance(raw, dict):
        items = list(raw.items())
    elif isinstance(raw, (list, tuple)):
        items = []
        for entry in raw:
            if isinstance(entry, (list, tuple)) and len(entry) >= 2:
                items.append((entry[0], entry[1]))
            elif isinstance(entry, str):
                items.append((entry, ""))
    else:
        items = [(line, "") for line in str(raw).replace("\r\n", "\n").split("\n")]

    for left, right in items:
        if right:
            src_raw, dst_raw = str(left), str(right)
        else:
            line = str(left or "").strip()
            if not line or line.startswith("#"):
                continue
            sep = "=>" if "=>" in line else ("->" if "->" in line else ("=" if "=" in line else ""))
            if not sep:
                continue
            src_raw, dst_raw = line.split(sep, 1)
        src = _norm_posix_prefix(src_raw)
        dst = _norm_posix_prefix(dst_raw)
        if src and dst:
            pairs.append((src, dst))

    pairs.sort(key=lambda pair: len(pair[0]), reverse=True)
    return pairs


def map_emby_strm_path(
    media_path: str,
    path_map: list[tuple[str, str]] | None = None,
    *,
    fallback_strm_root: str = "",
) -> str:
    """将 Emby/Jellyfin 报告的 `.strm` 路径转换为本容器可读取的真实文件路径。"""
    raw = str(media_path or "").strip()
    if not raw:
        return ""
    norm = raw.replace("\\", "/")
    for src, dst in path_map or ():
        if norm == src:
            return dst
        if src == "/":
            return f"{dst}{norm}" if dst != "/" else norm
        if norm.startswith(f"{src}/"):
            return f"{dst}{norm[len(src):]}"
    if Path(raw).is_file():
        return raw
    fb_root = _norm_posix_prefix(fallback_strm_root)
    if fb_root:
        root_name = fb_root.rsplit("/", 1)[-1]
        if root_name:
            marker = f"/{root_name}/"
            idx = norm.find(marker)
            if idx >= 0:
                candidate = f"{fb_root}{norm[idx + len(marker) - 1:]}"
                if Path(candidate).is_file():
                    return candidate
    return raw


def extract_dl_target_with_anchors_from_url(url_text: str) -> tuple[str, str, dict[str, str]] | None:
    """v2.54.0: 提取 `(drive_key, rel_path, anchors_dict)`，保留 .strm 中的签名 ?fid=&pc=&aid=&sz=&sig= 锚点供 :8097 O(1) 秒播。"""
    text = str(url_text or "").strip()
    if not text:
        return None
    m = _STRM_DL_RE.search(text)
    if not m:
        return None
    drive_key = m.group(1).strip().lower()
    rel_path = unquote(m.group(2).strip().lstrip("/"))
    if not drive_key or not rel_path:
        return None
    anchors: dict[str, str] = {}
    if "?" in text:
        try:
            from urllib.parse import parse_qs

            qs = parse_qs(urlsplit(text).query, keep_blank_values=False)
            for k in ("fid", "pc", "aid", "sz", "sig"):
                vals = qs.get(k)
                if vals and str(vals[0] or "").strip():
                    anchors[k] = str(vals[0]).strip()
        except Exception as exc:
            logger.debug("reverse_proxy parse strm anchor query failed: %s", exc)
    return drive_key, rel_path, anchors


def extract_dl_target_from_url(url_text: str) -> tuple[str, str] | None:
    """从 `/dl2/{drive}/{path}` 或 `/dl/{drive}/{path}` URL 提取 `(drive_key, rel_path)`。"""
    parsed = extract_dl_target_with_anchors_from_url(url_text)
    if parsed is None:
        return None
    return parsed[0], parsed[1]


def extract_dl_target_with_anchors_from_strm_file(
    strm_path: str,
    *,
    strm_path_map: Any = None,
    fallback_strm_root: str = "",
) -> tuple[str, str, dict[str, str]] | None:
    text_path = str(strm_path or "").strip()
    if not text_path.lower().endswith(".strm"):
        return None
    mapped_path = map_emby_strm_path(
        text_path,
        parse_strm_path_map(strm_path_map),
        fallback_strm_root=fallback_strm_root,
    )
    p = Path(mapped_path)
    if not p.is_file():
        return None
    try:
        content = p.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError as exc:
        logger.debug("reverse_proxy read strm failed path=%s err=%s", mapped_path, exc)
        return None
    first_line = content.splitlines()[0].strip() if content else ""
    return extract_dl_target_with_anchors_from_url(first_line)


def extract_dl_target_from_strm_file(
    strm_path: str,
    *,
    strm_path_map: Any = None,
    fallback_strm_root: str = "",
) -> tuple[str, str] | None:
    """从本地 `.strm` 文件中提取 `(drive_key, rel_path)`，供 Emby/Jellyfin 302 劫持复用自研 `/dl2/`。"""
    parsed = extract_dl_target_with_anchors_from_strm_file(
        strm_path,
        strm_path_map=strm_path_map,
        fallback_strm_root=fallback_strm_root,
    )
    if parsed is None:
        return None
    return parsed[0], parsed[1]


def extract_dl_target_with_anchors_from_media_path(
    media_path: str,
    *,
    strm_path_map: Any = None,
    fallback_strm_root: str = "",
) -> tuple[str, str, dict[str, str]] | None:
    text = str(media_path or "").strip()
    if not text:
        return None
    if text.lower().endswith(".strm"):
        return extract_dl_target_with_anchors_from_strm_file(
            text,
            strm_path_map=strm_path_map,
            fallback_strm_root=fallback_strm_root,
        )
    return extract_dl_target_with_anchors_from_url(text)


def extract_dl_target_from_media_path(
    media_path: str,
    *,
    strm_path_map: Any = None,
    fallback_strm_root: str = "",
) -> tuple[str, str] | None:
    """兼容 Emby/Jellyfin 返回 `.strm` 本地路径或已展开的 `/dl2/` 内网 URL。"""
    parsed = extract_dl_target_with_anchors_from_media_path(
        media_path,
        strm_path_map=strm_path_map,
        fallback_strm_root=fallback_strm_root,
    )
    if parsed is None:
        return None
    return parsed[0], parsed[1]


def _detect_emby_path_prefix(request_path: str) -> str:
    low = str(request_path or "").lower()
    if low.startswith("/emby/"):
        return "/emby"
    if low.startswith("/jellyfin/"):
        return "/jellyfin"
    return ""


def _infer_video_container_ext(rel_path: str, ms: dict[str, Any]) -> str:
    dot_idx = str(rel_path or "").rfind(".")
    if dot_idx >= 0:
        ext = str(rel_path)[dot_idx:].strip().lower()
        if ext in _VALID_VIDEO_EXTS:
            return ext
    raw_container = str(ms.get("Container") or "").split(",", 1)[0].strip().lower().lstrip(".")
    if raw_container:
        cand = f".{raw_container}"
        if cand in _VALID_VIDEO_EXTS:
            return cand
        if raw_container == "matroska":
            return ".mkv"
    return ".mp4"


def _complete_direct_stream_url(
    existing_ds_url: str,
    *,
    path_prefix: str,
    item_id: str,
    ms_id: str,
    ext: str,
    play_session_id: str,
    token: str,
) -> str:
    """无论原 DirectStreamUrl 是否相对路径，统一补全合法视频容器后缀、MediaSourceId 与 api_key。"""
    cleaned = str(existing_ds_url or "").strip()
    if not cleaned or cleaned.lower().startswith(("http://", "https://")):
        qs_pairs: list[tuple[str, str]] = [("Static", "true"), ("MediaSourceId", ms_id)]
        if play_session_id:
            qs_pairs.append(("PlaySessionId", play_session_id))
        if token:
            qs_pairs.append(("api_key", token))
        return f"{path_prefix}/Videos/{quote(str(item_id), safe='')}/stream{ext}?{urlencode(qs_pairs)}"

    parts = urlsplit(cleaned)
    ds_path = parts.path or f"{path_prefix}/Videos/{quote(str(item_id), safe='')}/stream{ext}"
    if not ds_path.startswith("/"):
        ds_path = f"/{ds_path}"
    last_seg = ds_path.rsplit("/", 1)[-1]
    low_last = last_seg.lower()
    if low_last in ("stream", "original"):
        ds_path = f"{ds_path}{ext}"
    elif low_last.startswith(("stream.", "original.")):
        cur_ext = "." + low_last.split(".", 1)[1]
        if cur_ext not in _VALID_VIDEO_EXTS:
            ds_path = ds_path[: len(ds_path) - len(cur_ext)] + ext

    pairs = list(parse_qsl(parts.query, keep_blank_values=True))

    def _upsert_param(
        pair_list: list[tuple[str, str]],
        key: str,
        value: str,
        *,
        aliases: set[str] | None = None,
    ) -> None:
        check_keys = {key.lower()} | ({a.lower() for a in aliases} if aliases else set())
        if any(k.lower() in check_keys and str(v or "").strip() for k, v in pair_list):
            return
        replaced = False
        next_list: list[tuple[str, str]] = []
        for k, v in pair_list:
            if k.lower() in check_keys and not str(v or "").strip():
                if not replaced:
                    next_list.append((key, value))
                    replaced = True
                continue
            next_list.append((k, v))
        if not replaced:
            next_list.append((key, value))
        pair_list[:] = next_list

    _upsert_param(pairs, "Static", "true")
    _upsert_param(pairs, "MediaSourceId", ms_id)
    if play_session_id:
        _upsert_param(pairs, "PlaySessionId", play_session_id)
    if token:
        _upsert_param(pairs, "api_key", token, aliases={"x-emby-token", "token"})
    return f"{ds_path}?{urlencode(pairs)}"


def rewrite_emby_playback_info_payload(
    payload: Any,
    *,
    item_id: str,
    request_path: str,
    token: str = "",
    strm_path_map: Any = None,
    fallback_strm_root: str = "",
    on_media_source_discovered: Callable[[str, str, str], None] | None = None,
    stats: dict[str, int] | None = None,
) -> tuple[Any, int]:
    """改写 Emby/Jellyfin `PlaybackInfo` JSON 中 `.strm` 媒体的播放路径。

    1. 尊重 Emby/Jellyfin 转码与 HLS Remux 判定：仅当原 MediaSource 支持直连/直传，或无 TranscodingUrl 时才改写 DirectStreamUrl；
    2. 无论原 DirectStreamUrl 是否为相对路径，统一补全合法视频容器后缀（.mkv/.mp4 等）、MediaSourceId 与 api_key；
    3. 始终脱敏内网 `/dl2/` Path（即使纯转码也记录 path_sanitized 确保写回脱敏 JSON），并经回调缓存供拉流 0-RTT 直取。
    """
    if not isinstance(payload, dict):
        if stats is not None:
            stats["rewritten"] = 0
            stats["path_sanitized"] = 0
        return payload, 0
    media_sources = payload.get("MediaSources")
    if not isinstance(media_sources, list) or not media_sources:
        if stats is not None:
            stats["rewritten"] = 0
            stats["path_sanitized"] = 0
        return payload, 0

    path_map = parse_strm_path_map(strm_path_map)
    path_prefix = _detect_emby_path_prefix(request_path)
    play_session_id = str(payload.get("PlaySessionId") or "").strip()
    rewritten = 0
    path_sanitized = 0

    for ms in media_sources:
        if not isinstance(ms, dict):
            continue
        ms_path = str(ms.get("Path") or "").strip()
        dl_target = extract_dl_target_from_media_path(
            ms_path,
            strm_path_map=path_map,
            fallback_strm_root=fallback_strm_root,
        )
        if dl_target is None:
            continue

        _drive_key, rel_path = dl_target
        ms_id = str(ms.get("Id") or item_id).strip() or item_id
        if callable(on_media_source_discovered):
            on_media_source_discovered(str(item_id), ms_id, ms_path)

        # 脱敏：绝不把 `.strm` 里的内网 IP 或播放防盗链 ?token= 暴露给客户端
        if ms_path.lower().startswith(("http://", "https://")):
            ms["Path"] = f"/{rel_path.lstrip('/')}"
            path_sanitized += 1

        orig_direct_play = bool(ms.get("SupportsDirectPlay"))
        orig_direct_stream = bool(ms.get("SupportsDirectStream"))
        orig_direct_stream_url = str(ms.get("DirectStreamUrl") or "").strip()
        has_transcoding_url = bool(str(ms.get("TranscodingUrl") or "").strip())
        if has_transcoding_url and not orig_direct_play and (not orig_direct_stream or not orig_direct_stream_url):
            # 尊重 Emby/Jellyfin 转码或 HLS Remux 决定（含仅音频转码/Remux），仅保留上方 Path 脱敏、不强行合成 DirectStreamUrl
            continue

        ms["SupportsDirectPlay"] = False
        ms["SupportsDirectStream"] = True
        ms["IsRemote"] = False
        ms["Protocol"] = "File"

        ext = _infer_video_container_ext(rel_path, ms)
        ms["DirectStreamUrl"] = _complete_direct_stream_url(
            orig_direct_stream_url,
            path_prefix=path_prefix,
            item_id=str(item_id),
            ms_id=ms_id,
            ext=ext,
            play_session_id=play_session_id,
            token=token,
        )
        rewritten += 1

    if stats is not None:
        stats["rewritten"] = rewritten
        stats["path_sanitized"] = path_sanitized
    if rewritten > 0:
        _record_rp_metric("playbackinfo_rewrites", rewritten)
    return payload, rewritten


def _hash_emby_token(token: str) -> str:
    clean = str(token or "").strip()
    if not clean:
        return ""
    return hashlib.sha256(clean.encode("utf-8", errors="ignore")).hexdigest()[:32]


def _extract_emby_token(request: Request) -> str:
    for key in ("x-emby-token", "x-mediabrowser-token"):
        val = str(request.headers.get(key) or "").strip()
        if val:
            return val
    for qk in ("api_key", "x-emby-token", "token"):
        val = _extract_query_param_ci(request, qk)
        if val:
            return val
    auth = str(request.headers.get("authorization") or "")
    m = re.search(r'Token="([^"]+)"', auth, re.IGNORECASE)
    return m.group(1).strip() if m else ""


def _ensure_upstream_user_agent(
    headers: tuple[tuple[str, str], ...] | list[tuple[str, str]] | None,
    ua: str,
) -> tuple[tuple[str, str], ...]:
    """B-2: 单跳反代未显式带 User-Agent 时自动透传客户端 UA，防 115 CDN 403 与误逐出健康账号。"""
    out = [(str(k), str(v)) for k, v in (headers or ()) if str(k or "").strip()]
    clean_ua = str(ua or "").strip()
    if clean_ua and not any(k.lower() == "user-agent" for k, _ in out):
        out.append(("User-Agent", clean_ua))
    return tuple(out)


def _is_explicit_false_flag(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw is False
    if raw is None:
        return False
    return str(raw).strip().lower() in {"false", "0"}


def _is_playback_info_browse_only(request: Request, body: bytes | None) -> bool:
    """M-6: 解析 query 与 POST JSON body 中的 IsPlayback / AutoOpenLiveStream，显式为 false 时判定仅详情浏览跳过抢跑预热。"""
    for qk in ("isplayback", "autoopenlivestream"):
        qv = _extract_query_param_ci(request, qk)
        if qv and _is_explicit_false_flag(qv):
            return True
    if body:
        try:
            parsed_body = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            parsed_body = None
        if isinstance(parsed_body, dict):
            for k, v in parsed_body.items():
                if str(k or "").strip().lower() in {"isplayback", "autoopenlivestream"} and _is_explicit_false_flag(v):
                    return True
    return False


def _extract_client_device_id(request: Request) -> str:
    for qk in ("DeviceId", "deviceId", "device_id"):
        val = str(request.query_params.get(qk) or "").strip()
        if val:
            return val
    for hk in ("x-emby-device-id", "x-mediabrowser-device-id"):
        val = str(request.headers.get(hk) or "").strip()
        if val:
            return val
    auth = str(request.headers.get("authorization") or "")
    auth_map = {k.lower(): v.strip() for k, v in _AUTH_KV_RE.findall(auth) if v.strip()}
    for key in ("deviceid", "client"):
        if auth_map.get(key):
            return auth_map[key]
    return str(request.headers.get("x-emby-client") or "").strip()


def is_browser_web_client(request: Request) -> bool:
    """精准识别浏览器 Web 播放器（用于无 CORS CDN 单跳反代兜底），绝不误伤原生播放器。"""
    ua = str(request.headers.get("user-agent") or "").strip()
    low_ua = ua.lower()
    if any(tok in low_ua for tok in _NATIVE_PLAYER_UA_TOKENS):
        return False
    if str(request.headers.get("origin") or "").strip():
        return True
    sfd = str(request.headers.get("sec-fetch-dest") or "").strip().lower()
    sfm = str(request.headers.get("sec-fetch-mode") or "").strip().lower()
    if sfd in ("video", "audio", "empty") or sfm in ("cors", "no-cors"):
        return True
    if "mozilla/5.0" in low_ua and any(tok in low_ua for tok in ("chrome/", "firefox/", "safari/", "edg/")):
        return True
    return False


def is_https_client_request(request: Request) -> bool:
    xfp = str(request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if xfp:
        return xfp == "https"
    return str(getattr(request.url, "scheme", "") or "").strip().lower() == "https"


def _extract_query_param_ci(request: Request, name: str) -> str:
    target = name.lower()
    for k, v in request.query_params.multi_items():
        if k.lower() == target and str(v or "").strip():
            return str(v).strip()
    return ""


def _build_proxy_asgi_app(
    target: dict[str, Any],
    networks: list[Any],
    *,
    default_strm_root: str = "/strm",
) -> Starlette:
    norm = normalize_proxy_target(target)
    target_url = str(norm.get("target_url") or "").strip().rstrip("/")
    target_type = str(norm.get("type") or "generic").strip().lower()
    strm_path_map = parse_strm_path_map(norm.get("strm_path_map"))
    rewrite_playback_info = bool(norm.get("rewrite_playback_info", True))
    bypass_intranet = bool(norm.get("bypass_intranet", False))
    target_bypass_nets = _parse_cidrs(norm.get("bypass_cidrs"))
    effective_bypass_nets = target_bypass_nets if target_bypass_nets else (networks if bypass_intranet else [])

    raw_max_conn = str(os.getenv("REVERSE_PROXY_MAX_CONNECTIONS") or "").strip()
    max_conns = max(64, min(1024, int(raw_max_conn))) if raw_max_conn.isdigit() else 256
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10.0, read=120.0, write=60.0, pool=15.0),
        follow_redirects=False,
        limits=httpx.Limits(max_connections=max_conns, max_keepalive_connections=min(64, max_conns // 2)),
    )
    # 30s 有界 LRU 缓存 Emby/Jellyfin Items 元数据；60s 有界 LRU 缓存 PlaybackInfo MediaSources.Path（按用户 token 隔离，0-RTT）
    _emby_item_cache: OrderedDict[tuple[str, str], tuple[float, dict[str, Any]]] = OrderedDict()
    _EMBY_ITEM_CACHE_MAX = 4096
    _EMBY_ITEM_CACHE_TTL = 30.0
    _pb_source_cache: OrderedDict[tuple[str, str, str], tuple[float, str]] = OrderedDict()
    _pb_source_epoch = _get_pb_source_cache_epoch()
    _PB_SOURCE_CACHE_MAX = 4096
    _PB_SOURCE_CACHE_TTL = 60.0
    _bg_prewarm_tasks: set[asyncio.Task[Any]] = set()

    def _sync_pb_source_epoch() -> None:
        nonlocal _pb_source_epoch
        cur_epoch = _get_pb_source_cache_epoch()
        if cur_epoch != _pb_source_epoch:
            _pb_source_cache.clear()
            _emby_item_cache.clear()
            _pb_source_epoch = cur_epoch

    def _put_pb_source_cache(
        token: str,
        item_id: str,
        ms_id: str,
        raw_ms_path: str,
        *,
        is_primary: bool = False,
    ) -> None:
        _sync_pb_source_epoch()
        tok_sig = _hash_emby_token(token)
        if not tok_sig or not item_id or not raw_ms_path:
            return
        now_m = time.monotonic()
        exp_m = now_m + _PB_SOURCE_CACHE_TTL
        keys_to_put = [(tok_sig, str(item_id), str(ms_id))]
        if is_primary:
            keys_to_put.append((tok_sig, str(item_id), ""))
        for k in keys_to_put:
            _pb_source_cache[k] = (exp_m, raw_ms_path)
            _pb_source_cache.move_to_end(k)
        while len(_pb_source_cache) > _PB_SOURCE_CACHE_MAX:
            _pb_source_cache.popitem(last=False)

    def _get_pb_source_cache(token: str, item_id: str, media_source_id: str) -> str | None:
        _sync_pb_source_epoch()
        tok_sig = _hash_emby_token(token)
        if not tok_sig or not item_id:
            return None
        now_m = time.monotonic()
        key = (tok_sig, str(item_id), str(media_source_id)) if media_source_id else (tok_sig, str(item_id), "")
        ent = _pb_source_cache.get(key)
        if ent is None:
            return None
        exp_m, raw_path = ent
        if now_m < exp_m and raw_path:
            _pb_source_cache.move_to_end(key)
            return raw_path
        _pb_source_cache.pop(key, None)
        return None

    def _schedule_playbackinfo_prewarm(
        discovered: list[tuple[str, str, dict[str, str]]],
        *,
        client_ip: str,
        device_id: str,
        request_ua: str,
        is_intranet: bool,
    ) -> None:
        """PlaybackInfo 命中后异步防抖抢跑预热直链（支持 115 记忆真实流 UA）。"""
        if not discovered:
            return
        if os.getenv("XXM_TESTING") == "1" and os.getenv("REVERSE_PROXY_TEST_PREWARM") != "1":
            return
        from app.extensions.runtime.drive_op import is_media_scanner_probe_ua
        from app.services import dl2_redirect
        from app.services.dl2_redirect_parts.pool_cache import run_in_dl2_playback_pool
        from app.services.dl2_redirect_parts.router import get_cached_dl2_playback_options_fast

        if not dl2_redirect.is_dl2_enabled() or not dl2_redirect.is_dl2_prewarm_enabled():
            return
        remembered_ua = get_remembered_stream_ua(client_ip, device_id)
        fallback_ua = "" if is_media_scanner_probe_ua(request_ua) else request_ua
        eff_ua = remembered_ua or fallback_ua
        ua_bucket = hashlib.sha1(eff_ua.encode("utf-8", errors="ignore")).hexdigest()[:12] if eff_ua else "default"

        drive_key, rel_path, anchors = discovered[0]
        spec = dl2_redirect.DL2_DRIVE_SPECS.get(drive_key)
        if spec is None:
            return
        # 115 强 UA 绑定盘：仅在记住真实流 UA（或非探针请求 UA）时才抢跑预热，避免浪费 quota
        if spec.ua_bound and not eff_ua:
            return

        now_m = time.monotonic()
        dedup_key = (drive_key, rel_path, ua_bucket)
        with _PB_PREWARM_LOCK:
            last_ts = _PB_PREWARM_RECENT.get(dedup_key)
            if last_ts is not None and (now_m - last_ts) < _PB_PREWARM_DEBOUNCE_SECONDS:
                return
            _PB_PREWARM_RECENT[dedup_key] = now_m
            _PB_PREWARM_RECENT.move_to_end(dedup_key)
            cutoff = now_m - 120.0
            while _PB_PREWARM_RECENT:
                oldest_k, oldest_ts = next(iter(_PB_PREWARM_RECENT.items()))
                if len(_PB_PREWARM_RECENT) > _PB_PREWARM_MAX or oldest_ts < cutoff:
                    _PB_PREWARM_RECENT.popitem(last=False)
                else:
                    break

        hint_aid = int(anchors["aid"]) if str(anchors.get("aid") or "").isdigit() else None
        hint_sz = int(anchors["sz"]) if str(anchors.get("sz") or "").isdigit() else 0

        async def _prewarm_task() -> None:
            try:
                from app.db.session import engine as db_engine, session_scope

                def _run_sync() -> None:
                    pb_opts = get_cached_dl2_playback_options_fast()
                    if pb_opts is None:
                        with session_scope(auto_commit=False) as db:
                            pb_opts = dl2_redirect.get_dl2_playback_options(db)
                    eff_q = dl2_redirect.resolve_effective_quark_quality(
                        drive_key,
                        pb_opts,
                        client_ip=client_ip,
                        force_wan=(not is_intranet),
                    )
                    dl2_redirect.resolve_for_redirect_in_fresh_session(
                        db_engine,
                        drive_key,
                        rel_path,
                        user_agent=eff_ua,
                        client_ip=client_ip,
                        is_head=False,
                        quality=eff_q,
                        already_decoded=True,
                        hint_fid=anchors.get("fid"),
                        hint_pick_code=anchors.get("pc", ""),
                        hint_account_id=hint_aid,
                        hint_size=hint_sz,
                        hint_sig=anchors.get("sig"),
                        from_prewarm=True,
                    )

                await run_in_dl2_playback_pool(_run_sync)
            except Exception as exc:
                logger.debug("reverse_proxy playbackinfo prewarm skipped drive=%s err=%s", drive_key, exc)

        task = asyncio.create_task(_prewarm_task())
        _bg_prewarm_tasks.add(task)
        task.add_done_callback(_bg_prewarm_tasks.discard)

    async def _fetch_emby_item_cached(item_id: str, token: str) -> dict[str, Any] | None:
        _sync_pb_source_epoch()
        # m-07: 使用 sha256[:32] 摘要避免 sha1[:8] 碰撞；双带 X-Emby-Token + Authorization 兼容非管理员家人账号
        tok_sig = hashlib.sha256(token.encode("utf-8", errors="ignore")).hexdigest()[:32]
        ck = (item_id, tok_sig)
        now_m = time.monotonic()
        cached_ent = _emby_item_cache.get(ck)
        if cached_ent is not None:
            exp_m, obj = cached_ent
            if now_m < exp_m:
                _emby_item_cache.move_to_end(ck)
                return obj
            _emby_item_cache.pop(ck, None)

        dual_headers = {
            "X-Emby-Token": token,
            "Authorization": f'MediaBrowser Token="{token}"',
        }
        candidate_urls = (
            [f"{target_url}/Items"]
            if target_url.lower().endswith("/emby")
            else [f"{target_url}/emby/Items", f"{target_url}/Items"]
        )
        info_resp: httpx.Response | None = None
        for idx, endpoint in enumerate(candidate_urls):
            resp = await client.get(
                endpoint,
                params={"Ids": item_id, "Fields": "Path,MediaSources"},
                headers=dual_headers,
                timeout=8.0,
            )
            info_resp = resp
            if resp.status_code != 404 or idx == len(candidate_urls) - 1:
                break
        if info_resp is None or info_resp.status_code != 200:
            return None
        items = (info_resp.json() or {}).get("Items") or []
        item_obj = (items[0] or {}) if items else {}
        if isinstance(item_obj, dict) and item_obj:
            _emby_item_cache[ck] = (now_m + _EMBY_ITEM_CACHE_TTL, item_obj)
            _emby_item_cache.move_to_end(ck)
            while len(_emby_item_cache) > _EMBY_ITEM_CACHE_MAX:
                _emby_item_cache.popitem(last=False)
            return item_obj
        return None

    async def _try_hijack_emby_302(
        request: Request,
        item_id: str,
        *,
        client_ip: str,
        is_intranet: bool,
    ) -> Response | None:
        token = _extract_emby_token(request)
        if not token:
            return None
        try:
            media_source_id = _extract_query_param_ci(request, "MediaSourceId")
            dl_target: tuple[str, str, dict[str, str]] | None = None

            # 1) 0-RTT 热缓存优先：按用户 token 隔离复用 PlaybackInfo 刚写入的 (tok_sig, item_id, media_source_id) -> Path
            hot_path = _get_pb_source_cache(token, item_id, media_source_id)
            if hot_path:
                dl_target = extract_dl_target_with_anchors_from_media_path(
                    hot_path,
                    strm_path_map=strm_path_map,
                    fallback_strm_root=default_strm_root,
                )

            # 2) 冷未命中：回查 Emby/Jellyfin /emby/Items -> /Items（双带鉴权头兼容非管理员家人账号）
            if dl_target is None:
                item_obj = await _fetch_emby_item_cached(item_id, token)
                if not item_obj:
                    return None
                media_sources = item_obj.get("MediaSources") or []
                matched_explicit_source = False
                if media_source_id and isinstance(media_sources, list):
                    for ms in media_sources:
                        if isinstance(ms, dict) and str(ms.get("Id") or "").strip() == media_source_id:
                            matched_explicit_source = True
                            dl_target = extract_dl_target_with_anchors_from_media_path(
                                str(ms.get("Path") or ""),
                                strm_path_map=strm_path_map,
                                fallback_strm_root=default_strm_root,
                            )
                            break
                    # P2-2 (M-19): 客户端明确指定 MediaSourceId 且该版本非 .strm 时直接透传 Emby，严禁劫持其他版本
                    if matched_explicit_source and dl_target is None:
                        return None
                if dl_target is None and not matched_explicit_source:
                    media_path = str(item_obj.get("Path") or "")
                    dl_target = extract_dl_target_with_anchors_from_media_path(
                        media_path,
                        strm_path_map=strm_path_map,
                        fallback_strm_root=default_strm_root,
                    )
                if dl_target is None and not matched_explicit_source and isinstance(media_sources, list):
                    for ms in media_sources:
                        if isinstance(ms, dict):
                            dl_target = extract_dl_target_with_anchors_from_media_path(
                                str(ms.get("Path") or ""),
                                strm_path_map=strm_path_map,
                                fallback_strm_root=default_strm_root,
                            )
                            if dl_target is not None:
                                break
            if dl_target is None:
                return None

            drive_key, rel_path, anchors = dl_target
            from app.db.session import engine as db_engine, session_scope
            from app.services import dl2_redirect
            from app.services.dl2_redirect_parts.pool_cache import async_probe_gate, run_in_dl2_playback_pool
            from app.services.dl2_redirect_parts.router import get_cached_dl2_playback_options_fast
            from app.services.dl2_stream_proxy import proxy_stream_response

            ua = str(request.headers.get("user-agent") or "")
            is_head = request.method.upper() == "HEAD"
            if not is_head and ua:
                remember_real_stream_ua(client_ip, _extract_client_device_id(request), ua)

            hint_aid = int(anchors["aid"]) if str(anchors.get("aid") or "").isdigit() else None
            hint_sz = int(anchors["sz"]) if str(anchors.get("sz") or "").isdigit() else 0

            def _resolve_sync():
                pb_opts = get_cached_dl2_playback_options_fast()
                if pb_opts is None:
                    with session_scope(auto_commit=False) as db:
                        pb_opts = dl2_redirect.get_dl2_playback_options(db)
                eff_quality = dl2_redirect.resolve_effective_quark_quality(
                    drive_key,
                    pb_opts,
                    client_ip=client_ip,
                    force_wan=(not is_intranet),
                )
                res = dl2_redirect.resolve_for_redirect_in_fresh_session(
                    db_engine,
                    drive_key,
                    rel_path,
                    user_agent=ua,
                    client_ip=client_ip,
                    is_head=is_head,
                    quality=eff_quality,
                    already_decoded=True,
                    hint_fid=anchors.get("fid"),
                    hint_pick_code=anchors.get("pc", ""),
                    hint_account_id=hint_aid,
                    hint_size=hint_sz,
                    hint_sig=anchors.get("sig"),
                )
                return res, pb_opts, eff_quality

            async with async_probe_gate(ua, is_head=is_head):
                (link, _cache_state, _res_ms, _hop_ms), pb_opts, eff_quality = await run_in_dl2_playback_pool(_resolve_sync)

            link_account_id = int(getattr(link, "account_id", 0) or 0)
            link_fid = str(getattr(link, "fid", "") or "")
            link_size = int(getattr(link, "size", 0) or 0)
            link_url = str(getattr(link, "url", "") or "")
            link_mode = str(getattr(link, "mode", "redirect") or "redirect")

            if not is_head and link_account_id > 0:
                dl2_redirect.schedule_next_episode_prewarm(
                    drive_key=drive_key,
                    clean_path=rel_path,
                    account_id=link_account_id,
                    user_agent=ua,
                    quality=eff_quality,
                    client_ip=client_ip,
                )

            if is_head and link_mode == "redirect":
                total_size, ct = await run_in_dl2_playback_pool(
                    lambda: dl2_redirect.probe_redirect_head_meta(
                        link_url,
                        cached_size=link_size,
                        clean_path=rel_path,
                        user_agent=ua,
                        drive_key=drive_key,
                        fid=link_fid,
                    )
                )
                hdrs = {
                    "Accept-Ranges": "bytes",
                    "Content-Type": ct,
                    "Cache-Control": "no-store, no-cache, must-revalidate",
                    "Pragma": "no-cache",
                    "X-CloudAutoStrm-Proxy": "302-head",
                }
                req_origin = str(request.headers.get("origin") or "").strip()
                if req_origin:
                    hdrs["Access-Control-Allow-Origin"] = req_origin
                    hdrs["Vary"] = "Origin"
                    hdrs["Access-Control-Expose-Headers"] = "Content-Length, Content-Range, Accept-Ranges"
                if total_size and total_size > 0:
                    hdrs["Content-Length"] = str(total_size)
                return Response(status_code=200, headers=hdrs)

            # 判定是否需 :8097 同进程单跳直出反代（避免回退 Emby 双跳）
            is_streaming_link = dl2_redirect.is_streaming_direct_link(link)
            use_single_hop_proxy = link_mode == "proxy"
            proxy_reason = "drive-proxy" if use_single_hop_proxy else ""
            if not use_single_hop_proxy and (
                drive_key == "quark" or "quark.cn" in urlsplit(link_url).netloc.lower()
            ):
                force_px, _ = dl2_redirect.should_force_quark_windowed_proxy(
                    request.headers.get("range"),
                    is_head=is_head,
                    transport_mode=str(pb_opts.get("quark_intranet_transport") or "auto"),
                    is_m3u8=is_streaming_link,
                )
                if force_px:
                    use_single_hop_proxy = True
                    proxy_reason = "quark-windowed"
            if not use_single_hop_proxy and not is_head:
                if is_https_client_request(request) and link_url.lower().startswith("http://"):
                    use_single_hop_proxy = True
                    proxy_reason = "https-mixed-content"
                elif is_browser_web_client(request) and drive_key in _NON_CORS_CDN_DRIVES:
                    use_single_hop_proxy = True
                    proxy_reason = "browser-cors"

            if use_single_hop_proxy:
                active_account = {
                    "id": link_account_id,
                    "name": str(getattr(link, "account_name", "") or ""),
                }

                def _evict_on_auth() -> None:
                    aid = int(active_account["id"] or 0)
                    if aid > 0:
                        from app.services.dl2_redirect_parts.pool_cache import evict_account_adapter_everywhere

                        spec = dl2_redirect.DL2_DRIVE_SPECS.get(drive_key)
                        eff_dt = spec.drive_type if spec is not None else drive_key
                        evict_account_adapter_everywhere(
                            aid,
                            drive_type=eff_dt,
                            account_name=active_account["name"] or None,
                        )
                        dl2_redirect.record_dl2_auth_failure(aid, active_account["name"], drive_key, "rp_single_hop_401_403")
                        dl2_redirect.dl2_link_cache.evict_account_path(aid, rel_path)

                def _refresh_upstream() -> tuple[str, tuple[tuple[str, str], ...]]:
                    old_id = int(active_account["id"] or 0)
                    if old_id > 0:
                        dl2_redirect.dl2_link_cache.evict_account_path(old_id, rel_path)
                    refreshed, _, _, _ = dl2_redirect.resolve_for_redirect_in_fresh_session(
                        db_engine,
                        drive_key,
                        rel_path,
                        user_agent=ua,
                        client_ip=client_ip,
                        nocache=True,
                        is_head=False,
                        quality=eff_quality,
                        already_decoded=True,
                        hint_fid=anchors.get("fid"),
                        hint_pick_code=anchors.get("pc", ""),
                        hint_account_id=hint_aid,
                        hint_size=hint_sz,
                        hint_sig=anchors.get("sig"),
                    )
                    active_account["id"] = int(getattr(refreshed, "account_id", 0) or 0)
                    active_account["name"] = str(getattr(refreshed, "account_name", "") or "")
                    return str(refreshed.url), _ensure_upstream_user_agent(
                        getattr(refreshed, "upstream_headers", ()),
                        ua,
                    )

                extra_px_hdrs: dict[str, str] = {
                    "Cache-Control": "no-store, no-cache, must-revalidate",
                    "Pragma": "no-cache",
                    "X-CloudAutoStrm-Proxy": f"single-hop-proxy:{proxy_reason}",
                }
                req_origin = str(request.headers.get("origin") or "").strip()
                if req_origin:
                    extra_px_hdrs["Access-Control-Allow-Origin"] = req_origin
                    extra_px_hdrs["Vary"] = "Origin"
                if not is_streaming_link:
                    extra_px_hdrs["Content-Disposition"] = dl2_redirect.build_rfc5987_content_disposition(rel_path)

                _record_rp_metric("hijack_302_hits")
                return await proxy_stream_response(
                    request,
                    drive_key=drive_key,
                    clean_path=rel_path,
                    fid=link_fid,
                    account_id=link_account_id,
                    upstream_url=link_url,
                    upstream_headers=_ensure_upstream_user_agent(
                        getattr(link, "upstream_headers", ()),
                        ua,
                    ),
                    extra_headers=extra_px_hdrs,
                    is_head=is_head,
                    file_size=link_size,
                    on_auth_error=_evict_on_auth,
                    refresh_upstream=_refresh_upstream,
                    proxy_url=str(getattr(link, "proxy_url", "") or ""),
                )

            _record_rp_metric("hijack_302_hits")
            redirect_headers: dict[str, str] = {
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "Pragma": "no-cache",
                "X-CloudAutoStrm-Proxy": "302-hijack",
            }
            if not is_streaming_link:
                redirect_headers["Content-Disposition"] = dl2_redirect.build_rfc5987_content_disposition(rel_path)
            return RedirectResponse(url=link_url, status_code=302, headers=redirect_headers)
        except Exception as exc:
            _record_rp_metric("hijack_fallbacks")
            logger.debug("reverse_proxy hijack fallback to upstream item=%s err=%s", item_id, exc)
        return None

    async def _ws_proxy_handler(websocket: WebSocket) -> None:
        """Starlette WebSocketRoute 双工透明转发（/embywebsocket、/socket 等）。"""
        import websockets

        path = websocket.url.path or "/"
        query = websocket.url.query
        if target_url.lower().startswith("https://"):
            ws_base = "wss://" + target_url[8:]
        elif target_url.lower().startswith("http://"):
            ws_base = "ws://" + target_url[7:]
        else:
            ws_base = target_url
        upstream_ws_url = f"{ws_base}{path}" + (f"?{query}" if query else "")

        fwd_headers: dict[str, str] = {}
        for k, v in websocket.headers.items():
            if k.lower() not in _WS_SKIP_HEADERS:
                fwd_headers[k] = v
        raw_subprotos = str(websocket.headers.get("sec-websocket-protocol") or "").strip()
        subprotocols = [p.strip() for p in raw_subprotos.split(",") if p.strip()] or None

        conn_sig = inspect.signature(websockets.connect)
        conn_kwargs: dict[str, Any] = {"open_timeout": 10}
        if subprotocols:
            conn_kwargs["subprotocols"] = subprotocols
        if "additional_headers" in conn_sig.parameters:
            conn_kwargs["additional_headers"] = fwd_headers
        elif "extra_headers" in conn_sig.parameters:
            conn_kwargs["extra_headers"] = fwd_headers
        if "proxy" in conn_sig.parameters:
            conn_kwargs["proxy"] = None

        try:
            async with websockets.connect(upstream_ws_url, **conn_kwargs) as upstream_ws:
                await websocket.accept(subprotocol=getattr(upstream_ws, "subprotocol", None))

                async def _client_to_upstream() -> None:
                    while True:
                        msg = await websocket.receive()
                        msg_type = msg.get("type")
                        if msg_type == "websocket.disconnect":
                            break
                        if msg.get("text") is not None:
                            await upstream_ws.send(msg["text"])
                        elif msg.get("bytes") is not None:
                            await upstream_ws.send(msg["bytes"])

                async def _upstream_to_client() -> None:
                    async for payload in upstream_ws:
                        if isinstance(payload, bytes):
                            await websocket.send_bytes(payload)
                        else:
                            await websocket.send_text(str(payload))

                t1 = asyncio.create_task(_client_to_upstream())
                t2 = asyncio.create_task(_upstream_to_client())
                done: set[asyncio.Task[Any]] = set()
                pending: set[asyncio.Task[Any]] = {t1, t2}
                try:
                    done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for p in pending:
                        if not p.done():
                            p.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                for d in done:
                    try:
                        d.result()
                    except (WebSocketDisconnect, asyncio.CancelledError) as ws_done_exc:
                        logger.debug("reverse_proxy ws relay closed: %s", type(ws_done_exc).__name__)
                    except Exception as inner_exc:
                        logger.debug("reverse_proxy ws relay ended: %s", inner_exc)
        except (WebSocketDisconnect, asyncio.CancelledError) as ws_outer_exc:
            logger.debug("reverse_proxy ws disconnected: %s", type(ws_outer_exc).__name__)
        except Exception as exc:
            logger.debug("reverse_proxy ws upstream error target=%s err=%s", target_url, exc)
            try:
                await websocket.close(code=1011)
            except Exception as close_exc:
                logger.debug("reverse_proxy ws close ignored: %s", close_exc)

    async def _proxy_handler(request: Request) -> Response:
        client_ip = resolve_proxy_client_ip(request, networks)
        path = request.url.path or "/"
        query = request.url.query
        is_intranet = is_client_intranet(client_ip, networks)
        should_bypass = bool(effective_bypass_nets and is_client_intranet(client_ip, effective_bypass_nets))
        if should_bypass:
            _record_rp_metric("intranet_bypasses")
        is_emby_hijack_active = target_type in ("emby", "jellyfin") and not should_bypass
        if is_emby_hijack_active and request.method.upper() in ("GET", "HEAD"):
            m = _EMBY_STREAM_RE.match(path)
            if m:
                hijacked = await _try_hijack_emby_302(
                    request,
                    m.group(1),
                    client_ip=client_ip,
                    is_intranet=is_intranet,
                )
                if hijacked is not None:
                    return hijacked

        upstream_url = f"{target_url}{path}"
        if query:
            upstream_url = f"{upstream_url}?{query}"

        fwd_headers = {
            k: v for k, v in request.headers.items()
            if k.lower() not in _REQ_HOP_BY_HOP
        }
        body: bytes | None = None
        if request.method.upper() not in ("GET", "HEAD", "OPTIONS"):
            cl_raw = str(request.headers.get("content-length") or "").strip()
            if cl_raw.isdigit() and int(cl_raw) > MAX_REVERSE_PROXY_BODY_BYTES:
                return Response(content="Payload Too Large", status_code=413)
            buf = bytearray()
            async for chunk in request.stream():
                if not chunk:
                    continue
                if len(buf) + len(chunk) > MAX_REVERSE_PROXY_BODY_BYTES:
                    return Response(content="Payload Too Large", status_code=413)
                buf.extend(chunk)
            body = bytes(buf)
        req = client.build_request(request.method, upstream_url, headers=fwd_headers, content=body)
        try:
            up_resp = await client.send(req, stream=True)
        except Exception as exc:
            _record_rp_metric("upstream_errors")
            logger.warning("reverse_proxy upstream error target=%s err=%s", target_url, exc)
            return Response(content=f"Bad Gateway: {type(exc).__name__}", status_code=502)

        # v2.45.1 / v2.60.0: Emby/Jellyfin PlaybackInfo JSON 改写 + 60s MediaSources 热缓存 + 异步防抖抢跑预热
        pb_match = (
            _EMBY_PLAYBACK_INFO_RE.match(path)
            if (is_emby_hijack_active and rewrite_playback_info and request.method.upper() in ("GET", "POST"))
            else None
        )
        if (
            pb_match is not None
            and up_resp.status_code == 200
            and "json" in str(up_resp.headers.get("content-type") or "").lower()
        ):
            try:
                raw_buf = bytearray()
                too_large = False
                async for chunk in up_resp.aiter_bytes(chunk_size=65536):
                    if not chunk:
                        continue
                    if len(raw_buf) + len(chunk) > MAX_PLAYBACK_INFO_REWRITE_BYTES:
                        # P2-2 (M-19): 溢出回退流式透传时必须保留触发 chunk，严禁丢失中间字节
                        raw_buf.extend(chunk)
                        too_large = True
                        break
                    raw_buf.extend(chunk)
                if not too_large:
                    await up_resp.aclose()
                    resp_headers = {
                        k: v for k, v in up_resp.headers.items()
                        if k.lower() not in _HOP_BY_HOP
                    }
                    try:
                        parsed = json.loads(raw_buf.decode("utf-8"))
                        pb_token = _extract_emby_token(request)
                        discovered_targets: list[tuple[str, str, dict[str, str]]] = []
                        primary_written = False

                        def _on_discovered(iid: str, msid: str, raw_p: str) -> None:
                            nonlocal primary_written
                            _put_pb_source_cache(
                                pb_token,
                                iid,
                                msid,
                                raw_p,
                                is_primary=(not primary_written),
                            )
                            primary_written = True
                            dt_parsed = extract_dl_target_with_anchors_from_media_path(
                                raw_p,
                                strm_path_map=strm_path_map,
                                fallback_strm_root=default_strm_root,
                            )
                            if dt_parsed is not None:
                                discovered_targets.append(dt_parsed)

                        pb_stats: dict[str, int] = {}
                        new_payload, rewritten_cnt = rewrite_emby_playback_info_payload(
                            parsed,
                            item_id=pb_match.group(1),
                            request_path=path,
                            token=pb_token,
                            strm_path_map=strm_path_map,
                            fallback_strm_root=default_strm_root,
                            on_media_source_discovered=_on_discovered,
                            stats=pb_stats,
                        )
                        if discovered_targets and not _is_playback_info_browse_only(request, body):
                            _schedule_playbackinfo_prewarm(
                                discovered_targets,
                                client_ip=client_ip,
                                device_id=_extract_client_device_id(request),
                                request_ua=str(request.headers.get("user-agent") or ""),
                                is_intranet=is_intranet,
                            )
                        sanitized_cnt = int(pb_stats.get("path_sanitized") or 0)
                        if rewritten_cnt > 0 or sanitized_cnt > 0:
                            out_bytes = json.dumps(new_payload, ensure_ascii=False).encode("utf-8")
                            resp_headers["X-CloudAutoStrm-Proxy"] = (
                                f"playbackinfo-rewrite:{rewritten_cnt}"
                                if rewritten_cnt > 0
                                else f"playbackinfo-sanitize:{sanitized_cnt}"
                            )
                            resp_headers["Content-Length"] = str(len(out_bytes))
                            return Response(
                                content=out_bytes,
                                status_code=200,
                                headers=resp_headers,
                                media_type="application/json; charset=utf-8",
                            )
                    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                        logger.debug("reverse_proxy playbackinfo parse skipped item=%s err=%s", pb_match.group(1), exc)
                    resp_headers["Content-Length"] = str(len(raw_buf))
                    return Response(content=bytes(raw_buf), status_code=200, headers=resp_headers)
                # 罕见超大 JSON：回退流式透传（先吐已缓冲前缀再继续流读）
                prefix_bytes = bytes(raw_buf)
                has_ce = bool(str(up_resp.headers.get("content-encoding") or "").strip())
                is_chunked = "chunked" in str(up_resp.headers.get("transfer-encoding") or "").lower()
                strip_resp_headers = _HOP_BY_HOP if (has_ce or is_chunked) else _RESP_UNCOMPRESSED_HOP_BY_HOP
                resp_headers = {
                    k: v for k, v in up_resp.headers.items()
                    if k.lower() not in strip_resp_headers
                }

                async def _stream_with_prefix():
                    try:
                        if prefix_bytes:
                            yield prefix_bytes
                        async for rest_chunk in up_resp.aiter_bytes(chunk_size=65536):
                            yield rest_chunk
                    finally:
                        await up_resp.aclose()

                return StreamingResponse(_stream_with_prefix(), status_code=up_resp.status_code, headers=resp_headers)
            except Exception as exc:
                await up_resp.aclose()
                logger.warning("reverse_proxy playbackinfo read error item=%s err=%s", pb_match.group(1), exc)
                return Response(content=f"Bad Gateway: {type(exc).__name__}", status_code=502)

        has_ce = bool(str(up_resp.headers.get("content-encoding") or "").strip())
        is_chunked = "chunked" in str(up_resp.headers.get("transfer-encoding") or "").lower()
        strip_resp_headers = _HOP_BY_HOP if (has_ce or is_chunked) else _RESP_UNCOMPRESSED_HOP_BY_HOP
        resp_headers = {
            k: v for k, v in up_resp.headers.items()
            if k.lower() not in strip_resp_headers
        }

        async def _stream():
            try:
                async for chunk in up_resp.aiter_bytes(chunk_size=65536):
                    yield chunk
            finally:
                await up_resp.aclose()

        return StreamingResponse(_stream(), status_code=up_resp.status_code, headers=resp_headers)

    async def _on_shutdown() -> None:
        for t in list(_bg_prewarm_tasks):
            t.cancel()
        if _bg_prewarm_tasks:
            await asyncio.gather(*list(_bg_prewarm_tasks), return_exceptions=True)
        await client.aclose()

    return Starlette(
        routes=[
            WebSocketRoute("/{path:path}", _ws_proxy_handler),
            Route("/{path:path}", _proxy_handler, methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]),
        ],
        on_shutdown=[_on_shutdown],
    )


def _is_port_released(host: str, port: int) -> bool:
    """确认指定端口已无活动监听且可重新绑定，防止 reload 时 EADDRINUSE。"""
    if port <= 0:
        return True
    listening, _ = _probe_tcp_listening(host, port, timeout=0.08)
    if listening:
        return False
    bind_host = "0.0.0.0" if host in ("", "*") else host
    family = socket.AF_INET6 if ":" in bind_host else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            if os.name != "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((bind_host, int(port)))
            return True
    except OSError as exc:
        logger.debug("reverse_proxy port still busy %s:%s (%s)", bind_host, port, exc)
        return False


def _wait_ports_released(ports: list[tuple[str, int]], *, timeout: float = 2.0) -> None:
    if not ports:
        return
    deadline = time.monotonic() + max(0.2, timeout)
    while time.monotonic() < deadline:
        if all(_is_port_released(h, p) for h, p in ports):
            return
        time.sleep(0.05)


def _wake_event_loop(loop: asyncio.AbstractEventLoop | None) -> None:
    if loop is None or loop.is_closed() or not loop.is_running():
        return
    try:
        loop.call_soon_threadsafe(lambda: None)
    except RuntimeError as exc:
        logger.debug("reverse_proxy wake loop ignored: %s", exc)


def _stop_all_locked() -> None:
    global _LOOP, _THREAD
    old_ports: list[tuple[str, int]] = []
    old_servers: list[Any] = []
    for info in list(_SERVERS.values()):
        host = str(info.get("host") or "0.0.0.0")
        port = int(info.get("port") or 0)
        if port > 0:
            old_ports.append((host, port))
        srv = info.get("server")
        if srv is not None:
            old_servers.append(srv)
            srv.should_exit = True
    old_loop = _LOOP
    old_thread = _THREAD
    if old_thread is not None and old_thread.is_alive() and old_thread is not threading.current_thread():
        _wake_event_loop(old_loop)
        old_thread.join(timeout=3.5)
        if old_thread.is_alive():
            # 存在长连接导致优雅退出超时：先发 force_exit 让 uvicorn 走 shutdown() 释放监听 socket
            for srv in old_servers:
                srv.force_exit = True
                srv.should_exit = True
            _wake_event_loop(old_loop)
            old_thread.join(timeout=2.5)
        if old_thread.is_alive():
            # 兜底显式关闭底层监听 socket，避免停 loop 时遗留绑定端口导致下次 reload 失败
            for srv in old_servers:
                for raw_srv in getattr(srv, "servers", None) or []:
                    try:
                        if old_loop is not None and not old_loop.is_closed() and old_loop.is_running():
                            old_loop.call_soon_threadsafe(raw_srv.close)
                        else:
                            raw_srv.close()
                    except Exception as exc:
                        logger.debug("reverse_proxy close raw server ignored: %s", exc)
            if old_loop is not None and not old_loop.is_closed() and old_loop.is_running():
                try:
                    old_loop.call_soon_threadsafe(old_loop.stop)
                except Exception as exc:
                    logger.debug("reverse_proxy loop stop ignored: %s", exc)
            old_thread.join(timeout=1.5)
    _SERVERS.clear()
    _LOOP = None
    _THREAD = None
    _wait_ports_released(old_ports, timeout=2.0)


def normalize_proxy_target(target: dict[str, Any]) -> dict[str, Any]:
    """将反代目标规整为统一规范字段（target_url + listen_addr + strm_path_map + rewrite_playback_info），同时向下兼容旧 url / listen_port。"""
    if not isinstance(target, dict):
        return {}
    out = dict(target)
    target_url = str(target.get("target_url") or target.get("url") or "").strip()
    out["target_url"] = target_url
    out.pop("url", None)
    raw_addr = str(target.get("listen_addr") or "").strip()
    raw_port = target.get("listen_port")
    if not raw_addr and raw_port is not None and str(raw_port).strip():
        port_text = str(raw_port).strip()
        raw_addr = f":{port_text}" if port_text.isdigit() else port_text
    elif raw_addr.isdigit():
        raw_addr = f":{raw_addr}"
    out["listen_addr"] = raw_addr
    out.pop("listen_port", None)
    out["strm_path_map"] = str(target.get("strm_path_map") or "").strip()
    raw_rewrite = target.get("rewrite_playback_info")
    out["rewrite_playback_info"] = True if raw_rewrite is None else bool(raw_rewrite)
    raw_bypass = target.get("bypass_intranet")
    if isinstance(raw_bypass, bool):
        out["bypass_intranet"] = raw_bypass
    elif isinstance(raw_bypass, str):
        out["bypass_intranet"] = raw_bypass.strip().lower() in {"1", "true", "yes", "on"}
    else:
        out["bypass_intranet"] = bool(raw_bypass) if raw_bypass is not None else False
    raw_bypass_cidrs = target.get("bypass_cidrs")
    if isinstance(raw_bypass_cidrs, (list, tuple)):
        out["bypass_cidrs"] = [str(c or "").strip() for c in raw_bypass_cidrs if str(c or "").strip()]
    elif isinstance(raw_bypass_cidrs, str) and raw_bypass_cidrs.strip():
        out["bypass_cidrs"] = [
            c.strip()
            for c in raw_bypass_cidrs.replace("\r\n", "\n").replace("\n", ",").split(",")
            if c.strip()
        ]
    else:
        out["bypass_cidrs"] = []
    return out


class _ThreadedUvicornServer(uvicorn.Server):
    """在非主线程中运行的 uvicorn Server：禁用 signal handler 注册，避免主线程外静默失败或异常退出。"""

    def install_signal_handlers(self) -> None:
        return None


def parse_proxy_target_listen_addr(target: dict[str, Any]) -> tuple[str, int]:
    """统一解析 proxy_targets 的监听地址与端口：同时兼容 listen_addr（如 ':8097'/'0.0.0.0:8097'）与 listen_port。"""
    if not isinstance(target, dict):
        return "", 0
    if target.get("enabled") is False:
        return "", 0

    host = "0.0.0.0"
    port = 0
    raw_port = target.get("listen_port")
    if raw_port is not None and str(raw_port).strip() != "":
        try:
            port = int(str(raw_port).strip())
        except (TypeError, ValueError):
            port = 0

    raw_addr = str(target.get("listen_addr") or "").strip()
    if port <= 0 and raw_addr:
        if raw_addr.isdigit():
            port = int(raw_addr)
        elif raw_addr.startswith("[") and "]:" in raw_addr:
            h_part, p_part = raw_addr.rsplit("]:", 1)
            host = h_part.lstrip("[").strip() or "::"
            if p_part.strip().isdigit():
                port = int(p_part.strip())
        elif ":" in raw_addr:
            h_part, p_part = raw_addr.rsplit(":", 1)
            host = h_part.strip() or "0.0.0.0"
            if p_part.strip().isdigit():
                port = int(p_part.strip())
    elif raw_addr and ":" in raw_addr:
        h_part = raw_addr.rsplit(":", 1)[0].strip().strip("[]")
        if h_part:
            host = h_part

    return host, port


def _probe_tcp_listening(host: str, port: int, *, timeout: float = 0.8) -> tuple[bool, str]:
    probe_host = "127.0.0.1" if host in ("", "0.0.0.0", "::", "*") else host
    try:
        with socket.create_connection((probe_host, int(port)), timeout=timeout):
            return True, ""
    except OSError as exc:
        return False, str(exc)


def stop_reverse_proxy() -> None:
    """服务退出时优雅关闭可选纯 Python 反代 302 监听服务（幂等）。"""
    with _STATE_LOCK:
        _stop_all_locked()


def reload_reverse_proxy() -> dict[str, Any]:
    """按配置热重载可选纯 Python 反代 302 插件（默认关闭时零开销立即返回）。"""
    global _LOOP, _THREAD, _LAST_ERROR, _LAST_ERROR_TRANSIENT
    with _STATE_LOCK:
        _stop_all_locked()
        _LAST_ERROR = ""
        _LAST_ERROR_TRANSIENT = False
        if not is_reverse_proxy_enabled():
            return get_reverse_proxy_status()

        try:
            from sqlalchemy import select
            from app.db.session import session_scope
            from app.models.dl302_setting import DL302Setting
            from app.services.dl302_settings import load_dl302_config

            # M-2: 纯只读加载配置，严禁调用 get_or_create 触发写锁
            with session_scope(auto_commit=False) as db:
                row = db.execute(select(DL302Setting).order_by(DL302Setting.id.asc())).scalars().first()
                cfg = load_dl302_config(row) if row is not None else {}
        except Exception as exc:
            _LAST_ERROR = f"读取反代配置失败：{exc}"
            _LAST_ERROR_TRANSIENT = True
            logger.warning("reverse_proxy load config failed: %s", exc)
            return get_reverse_proxy_status()

        raw_targets = list(cfg.get("proxy_targets") or [])
        networks = _parse_cidrs(cfg.get("intranet_cidrs"))
        default_strm_root = str(cfg.get("strm_root_dir") or "/strm").strip() or "/strm"
        valid_targets: list[tuple[str, int, dict[str, Any]]] = []
        seen_ports: set[int] = set()
        skipped_reasons: list[str] = []
        for raw_t in raw_targets:
            if not isinstance(raw_t, dict):
                continue
            t = normalize_proxy_target(raw_t)
            if t.get("enabled") is False:
                continue
            bind_host, port = parse_proxy_target_listen_addr(t)
            url = str(t.get("target_url") or "").strip()
            parsed_u = urlsplit(url)
            scheme = parsed_u.scheme.lower()
            if port < 1024 or port > 65535 or port in _RESERVED_PORTS or port in seen_ports:
                skipped_reasons.append(f"非法或冲突端口({t.get('listen_addr') or raw_t.get('listen_port')})")
                continue
            if scheme not in ("http", "https"):
                skipped_reasons.append(f"非法目标地址({url or '空'})")
                continue
            from app.core.net_safety import validate_outbound_url

            try:
                validate_outbound_url(url, allow_private_networks=True, allow_loopback=False)
            except ValueError as exc:
                skipped_reasons.append(f"目标地址被安全策略拦截({exc})")
                continue
            t_host = (parsed_u.hostname or "").strip().lower().rstrip(".")
            if t_host in {"127.0.0.1", "localhost", "::1", "0.0.0.0", "host.docker.internal"}:
                skipped_reasons.append(f"禁止反代指向本机内部后端服务({url})")
                continue
            seen_ports.add(port)
            valid_targets.append((bind_host, port, t))

        if not valid_targets:
            if skipped_reasons:
                _LAST_ERROR = "无有效可监听的反代目标：" + "；".join(skipped_reasons[:3])
            return get_reverse_proxy_status()

        loop = asyncio.new_event_loop()
        _LOOP = loop
        servers_to_run: list[tuple[str, int, _ThreadedUvicornServer]] = []
        for bind_host, port, t in valid_targets:
            asgi_app = _build_proxy_asgi_app(t, networks, default_strm_root=default_strm_root)
            u_cfg = uvicorn.Config(
                asgi_app,
                host=bind_host,
                port=port,
                log_level="warning",
                access_log=False,
                lifespan="on",
                timeout_graceful_shutdown=2,
            )
            srv = _ThreadedUvicornServer(u_cfg)
            servers_to_run.append((bind_host, port, srv))
            _SERVERS[port] = {
                "host": bind_host,
                "port": port,
                "listen_addr": f"{'' if bind_host == '0.0.0.0' else bind_host}:{port}",
                "type": str(t.get("type") or "generic"),
                "target_url": str(t.get("target_url") or t.get("url") or ""),
                "rewrite_playback_info": bool(t.get("rewrite_playback_info", True)),
                "strm_path_map_count": len(parse_strm_path_map(t.get("strm_path_map"))),
                "server": srv,
                "listening": False,
                "error": None,
            }

        def _runner() -> None:
            global _LAST_ERROR
            asyncio.set_event_loop(loop)

            async def _serve_one(port_num: int, server_obj: _ThreadedUvicornServer) -> None:
                try:
                    await server_obj.serve()
                except BaseException as exc:  # 捕获 SystemExit（uvicorn 端口绑定失败会 sys.exit(1)）
                    if isinstance(exc, SystemExit):
                        err_msg = f"端口 {port_num} 绑定失败（可能已被占用或无权限监听，exit={exc.code}）"
                    else:
                        err_msg = f"端口 {port_num} 监听失败：{exc}"
                    logger.warning("reverse_proxy listener failed port=%s err=%s", port_num, err_msg)
                    with _STATE_LOCK:
                        info = _SERVERS.get(port_num)
                        if info is not None and info.get("server") is server_obj:
                            info["listening"] = False
                            info["error"] = err_msg
                            _LAST_ERROR = err_msg

            try:
                loop.run_until_complete(asyncio.gather(*(_serve_one(p, s) for _, p, s in servers_to_run)))
            except BaseException as exc:
                err_msg = f"反代监听线程异常退出：{exc}"
                logger.warning("reverse_proxy runner stopped: %s", exc)
                with _STATE_LOCK:
                    if _THREAD is threading.current_thread():
                        _LAST_ERROR = err_msg
            finally:
                try:
                    loop.close()
                except Exception as close_exc:
                    logger.debug("reverse_proxy loop close ignored: %s", close_exc)

        thread = threading.Thread(target=_runner, name="dl2-reverse-proxy", daemon=True)
        thread.start()
        _THREAD = thread

        # 等待子线程完成实际 socket bind（最多 3 秒），并对每个端口做真实本地 TCP 自连接校验
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if not thread.is_alive():
                break
            all_settled = all(
                bool(getattr(s, "started", False)) or bool((_SERVERS.get(p) or {}).get("error"))
                for _, p, s in servers_to_run
            )
            if all_settled:
                break
            time.sleep(0.05)

        errors: list[str] = []
        active_ports: list[int] = []
        for bind_host, port, srv in servers_to_run:
            info = _SERVERS.get(port)
            if info is None:
                continue
            if info.get("error"):
                info["listening"] = False
                errors.append(str(info["error"]))
                continue
            if not thread.is_alive() or not getattr(srv, "started", False) or getattr(srv, "should_exit", False):
                err_msg = f"端口 {port} 未完成监听启动（thread_alive={thread.is_alive()}, started={getattr(srv, 'started', False)}）"
                info["listening"] = False
                info["error"] = err_msg
                errors.append(err_msg)
                continue
            tcp_ok, tcp_err = _probe_tcp_listening(bind_host, port, timeout=0.8)
            info["listening"] = tcp_ok
            if tcp_ok:
                active_ports.append(port)
            else:
                err_msg = f"端口 {port} 自连接校验失败：{tcp_err}"
                info["error"] = err_msg
                errors.append(err_msg)

        if errors:
            _LAST_ERROR = "；".join(errors)
            logger.warning("reverse_proxy reload finished with errors: %s", _LAST_ERROR)
        else:
            logger.info("reverse_proxy started %d verified python listener(s): %s", len(active_ports), sorted(active_ports))
    return get_reverse_proxy_status()


_RP_METRICS_LOCK = threading.Lock()
_RP_METRICS: dict[str, int] = {
    "hijack_302_hits": 0,
    "hijack_fallbacks": 0,
    "playbackinfo_rewrites": 0,
    "intranet_bypasses": 0,
    "upstream_errors": 0,
}


def _record_rp_metric(key: str, delta: int = 1) -> None:
    with _RP_METRICS_LOCK:
        _RP_METRICS[key] = int(_RP_METRICS.get(key, 0)) + max(1, int(delta))


def snapshot_reverse_proxy_metrics() -> dict[str, int]:
    with _RP_METRICS_LOCK:
        return dict(_RP_METRICS)


def get_reverse_proxy_status() -> dict[str, Any]:
    env_mode = get_reverse_proxy_env_mode()
    enabled = env_mode != "off"
    with _STATE_LOCK:
        thread_alive = bool(_THREAD is not None and _THREAD.is_alive())
        last_error = _LAST_ERROR
        server_infos = sorted(_SERVERS.values(), key=lambda x: x["port"])
        listeners: list[dict[str, Any]] = []
        verified_count = 0
        for info in server_infos:
            srv = info.get("server")
            is_listening = bool(
                enabled
                and thread_alive
                and srv is not None
                and getattr(srv, "started", False)
                and not getattr(srv, "should_exit", False)
                and info.get("listening")
                and not info.get("error")
            )
            if is_listening:
                verified_count += 1
            listeners.append(
                {
                    "host": info.get("host", "0.0.0.0"),
                    "port": info["port"],
                    "listen_addr": info.get("listen_addr", f":{info['port']}"),
                    "type": info["type"],
                    "target_url": info["target_url"],
                    "rewrite_playback_info": bool(info.get("rewrite_playback_info", True)),
                    "strm_path_map_count": int(info.get("strm_path_map_count") or 0),
                    "listening": is_listening,
                    "error": info.get("error"),
                }
            )
    running = bool(enabled and verified_count > 0)
    return {
        "enabled": enabled,
        "env_mode": env_mode,
        "running": running,
        "mode": "python_plugin",
        "listeners": listeners,
        "metrics": snapshot_reverse_proxy_metrics(),
        "last_error": last_error or None,
        "note": (
            f"纯 Python 反代 302 运行中（模式={env_mode}，已校验监听 {verified_count}/{len(listeners)} 个端口）"
            if running
            else (
                f"反代启动异常：{last_error}"
                if (enabled and last_error)
                else (
                    "自动就绪（未配置有效 proxy_targets，零线程零端口开销）"
                    if (enabled and env_mode == "auto")
                    else (
                        "已启用但尚未配置有效 proxy_targets"
                        if enabled
                        else "已通过 REVERSE_PROXY_302_ENABLED=0 强制关闭（零资源占用）"
                    )
                )
            )
        ),
    }
