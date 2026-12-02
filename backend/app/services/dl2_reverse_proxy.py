"""v2.33.0: 可选纯 Python 播放器反代 302 插件（默认关闭、零开销、复用现有 `proxy_targets` 配置 UI）。

设计原则：
1. 默认关闭（`REVERSE_PROXY_302_ENABLED=0`），不监听额外端口、不启动后台线程、零内存/CPU 占用；
2. 用户显式开启 `REVERSE_PROXY_302_ENABLED=1` 且在「302 设置 → 反代设置」配置 `proxy_targets` 后，
   自动在独立 asyncio 守护线程中为每个目标启动轻量 ASGI 反向代理（复用 `httpx.AsyncClient` 长连接池）；
3. 支持内网 CIDR 直连旁路（命中内网网段时不做 302 劫持）；
4. 对 Emby / Jellyfin 播放流接口（`/Videos/{id}/stream`、`/Items/{id}/Download`）自动读取 `.strm` 指向的
   自研 `/dl2/`（或 `/dl/`）路径，命中真 302 驱动直接 `307` 重定向到网盘 CDN，否则透传或走流式代理。
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
from pathlib import Path
import re
import threading
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response, StreamingResponse
from starlette.routing import Route
import uvicorn

logger = logging.getLogger(__name__)

_EMBY_STREAM_RE = re.compile(
    r"^(?:/emby|/jellyfin)?/(?:Videos|Items)/([^/]+)/(?:stream(?:\.[^/]+)?|original(?:\.[^/]+)?|Download)$",
    re.IGNORECASE,
)
_STRM_DL_RE = re.compile(r"/dl2?/([^/]+)/([^?#]+)")
_HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
})
_RESERVED_PORTS = frozenset({5115, 8000})
MAX_REVERSE_PROXY_BODY_BYTES = 50 * 1024 * 1024  # 50 MiB 请求体上限，防止大 POST OOM

_STATE_LOCK = threading.Lock()
_LOOP: asyncio.AbstractEventLoop | None = None
_THREAD: threading.Thread | None = None
_SERVERS: dict[int, dict[str, Any]] = {}
_LAST_ERROR: str = ""


def is_reverse_proxy_enabled() -> bool:
    raw = str(os.environ.get("REVERSE_PROXY_302_ENABLED", "0") or "0").strip().lower()
    return raw in {"1", "true", "yes", "on"}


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


def is_client_intranet(client_ip: str, networks: list[Any]) -> bool:
    if not client_ip or not networks:
        return False
    try:
        addr = ipaddress.ip_address(client_ip.strip())
    except ValueError as exc:
        logger.debug("reverse_proxy invalid client_ip=%s: %s", client_ip, exc)
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return any(addr in net for net in networks)


def extract_dl_target_from_strm_file(strm_path: str) -> tuple[str, str] | None:
    """从本地 `.strm` 文件中提取 `(drive_key, rel_path)`，供 Emby/Jellyfin 302 劫持复用自研 `/dl2/`。"""
    text_path = str(strm_path or "").strip()
    if not text_path.lower().endswith(".strm"):
        return None
    p = Path(text_path)
    if not p.is_file():
        return None
    try:
        content = p.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError as exc:
        logger.debug("reverse_proxy read strm failed path=%s err=%s", text_path, exc)
        return None
    first_line = content.splitlines()[0].strip() if content else ""
    m = _STRM_DL_RE.search(first_line)
    if not m:
        return None
    drive_key = m.group(1).strip().lower()
    rel_path = unquote(m.group(2).strip().lstrip("/"))
    if not drive_key or not rel_path:
        return None
    return drive_key, rel_path


def _extract_emby_token(request: Request) -> str:
    for key in ("x-emby-token", "x-mediabrowser-token"):
        val = str(request.headers.get(key) or "").strip()
        if val:
            return val
    for qk in ("api_key", "X-Emby-Token", "Token"):
        val = str(request.query_params.get(qk) or "").strip()
        if val:
            return val
    auth = str(request.headers.get("authorization") or "")
    m = re.search(r'Token="([^"]+)"', auth, re.IGNORECASE)
    return m.group(1).strip() if m else ""


def _build_proxy_asgi_app(target: dict[str, Any], networks: list[Any]) -> Starlette:
    target_url = str(target.get("url") or target.get("target_url") or "").strip().rstrip("/")
    target_type = str(target.get("type") or "generic").strip().lower()
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10.0, read=120.0, write=60.0, pool=10.0),
        follow_redirects=False,
        limits=httpx.Limits(max_connections=64, max_keepalive_connections=16),
    )

    async def _try_hijack_emby_302(request: Request, item_id: str) -> Response | None:
        token = _extract_emby_token(request)
        if not token:
            return None
        try:
            info_resp = await client.get(
                f"{target_url}/Items",
                params={"Ids": item_id, "Fields": "Path", "api_key": token},
                timeout=8.0,
            )
            if info_resp.status_code != 200:
                return None
            items = (info_resp.json() or {}).get("Items") or []
            media_path = str((items[0] or {}).get("Path") or "") if items else ""
            dl_target = extract_dl_target_from_strm_file(media_path)
            if dl_target is None:
                return None
            drive_key, rel_path = dl_target
            from app.db.session import SessionLocal
            from app.services import dl2_redirect

            ua = str(request.headers.get("user-agent") or "")
            is_head = request.method.upper() == "HEAD"

            def _resolve_sync():
                with SessionLocal() as db:
                    return dl2_redirect.resolve_for_redirect(
                        db, drive_key, rel_path, user_agent=ua, is_head=is_head
                    )

            link, _cache_state, _res_ms, _hop_ms = await asyncio.to_thread(_resolve_sync)
            if link.mode == "redirect":
                if is_head:
                    total_size, ct = await asyncio.to_thread(
                        dl2_redirect.probe_redirect_head_meta,
                        link.url,
                        cached_size=link.size,
                        clean_path=rel_path,
                        user_agent=ua,
                    )
                    hdrs = {"Accept-Ranges": "bytes", "Content-Type": ct, "X-CloudAutoStrm-Proxy": "302-head"}
                    if total_size and total_size > 0:
                        hdrs["Content-Length"] = str(total_size)
                    return Response(status_code=200, headers=hdrs)
                return RedirectResponse(url=link.url, status_code=307, headers={"X-CloudAutoStrm-Proxy": "302-hijack"})
        except Exception as exc:
            logger.debug("reverse_proxy hijack fallback to upstream item=%s err=%s", item_id, exc)
        return None

    async def _proxy_handler(request: Request) -> Response:
        client_ip = (request.client.host if request.client else "") or ""
        path = request.url.path or "/"
        query = request.url.query
        if target_type in ("emby", "jellyfin") and not is_client_intranet(client_ip, networks):
            m = _EMBY_STREAM_RE.match(path)
            if m:
                hijacked = await _try_hijack_emby_302(request, m.group(1))
                if hijacked is not None:
                    return hijacked

        upstream_url = f"{target_url}{path}"
        if query:
            upstream_url = f"{upstream_url}?{query}"

        fwd_headers = {
            k: v for k, v in request.headers.items()
            if k.lower() not in _HOP_BY_HOP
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
            logger.warning("reverse_proxy upstream error target=%s err=%s", target_url, exc)
            return Response(content=f"Bad Gateway: {type(exc).__name__}", status_code=502)

        resp_headers = {
            k: v for k, v in up_resp.headers.items()
            if k.lower() not in _HOP_BY_HOP
        }

        async def _stream():
            try:
                async for chunk in up_resp.aiter_bytes(chunk_size=65536):
                    yield chunk
            finally:
                await up_resp.aclose()

        return StreamingResponse(_stream(), status_code=up_resp.status_code, headers=resp_headers)

    async def _on_shutdown() -> None:
        await client.aclose()

    return Starlette(
        routes=[Route("/{path:path}", _proxy_handler, methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])],
        on_shutdown=[_on_shutdown],
    )


def _stop_all_locked() -> None:
    global _LOOP, _THREAD
    for info in list(_SERVERS.values()):
        srv = info.get("server")
        if srv is not None:
            srv.should_exit = True
    _SERVERS.clear()
    old_loop = _LOOP
    old_thread = _THREAD
    if old_loop is not None and old_loop.is_running():
        try:
            old_loop.call_soon_threadsafe(old_loop.stop)
        except Exception as exc:
            logger.debug("reverse_proxy loop stop ignored: %s", exc)
    _LOOP = None
    _THREAD = None
    if old_thread is not None and old_thread.is_alive() and old_thread is not threading.current_thread():
        old_thread.join(timeout=2.0)


def reload_reverse_proxy() -> dict[str, Any]:
    """按配置热重载可选纯 Python 反代 302 插件（默认关闭时零开销立即返回）。"""
    global _LOOP, _THREAD, _LAST_ERROR
    with _STATE_LOCK:
        _stop_all_locked()
        _LAST_ERROR = ""
        if not is_reverse_proxy_enabled():
            return get_reverse_proxy_status()

        try:
            from app.db.session import SessionLocal
            from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config

            with SessionLocal() as db:
                cfg = load_dl302_config(get_or_create_dl302_setting(db))
        except Exception as exc:
            _LAST_ERROR = f"读取反代配置失败：{exc}"
            logger.warning("reverse_proxy load config failed: %s", exc)
            return get_reverse_proxy_status()

        raw_targets = list(cfg.get("proxy_targets") or [])
        networks = _parse_cidrs(cfg.get("intranet_cidrs"))
        valid_targets: list[tuple[int, dict[str, Any]]] = []
        seen_ports: set[int] = set()
        for t in raw_targets:
            if not isinstance(t, dict):
                continue
            port = int(t.get("listen_port") or 0)
            url = str(t.get("url") or t.get("target_url") or "").strip()
            scheme = urlsplit(url).scheme.lower()
            if port < 1024 or port > 65535 or port in _RESERVED_PORTS or port in seen_ports:
                continue
            if scheme not in ("http", "https"):
                continue
            seen_ports.add(port)
            valid_targets.append((port, t))

        if not valid_targets:
            return get_reverse_proxy_status()

        loop = asyncio.new_event_loop()
        _LOOP = loop
        servers_to_run: list[uvicorn.Server] = []
        for port, t in valid_targets:
            asgi_app = _build_proxy_asgi_app(t, networks)
            u_cfg = uvicorn.Config(asgi_app, host="0.0.0.0", port=port, log_level="warning", access_log=False)
            srv = uvicorn.Server(u_cfg)
            servers_to_run.append(srv)
            _SERVERS[port] = {
                "port": port,
                "type": str(t.get("type") or "generic"),
                "target_url": str(t.get("url") or t.get("target_url") or ""),
                "server": srv,
            }

        def _runner() -> None:
            asyncio.set_event_loop(loop)
            try:
                loop.run_until_complete(asyncio.gather(*(s.serve() for s in servers_to_run)))
            except Exception as exc:
                logger.warning("reverse_proxy runner stopped: %s", exc)
            finally:
                loop.close()

        thread = threading.Thread(target=_runner, name="dl2-reverse-proxy", daemon=True)
        thread.start()
        _THREAD = thread
        logger.info("reverse_proxy started %d python listener(s): %s", len(valid_targets), sorted(seen_ports))
    return get_reverse_proxy_status()


def get_reverse_proxy_status() -> dict[str, Any]:
    enabled = is_reverse_proxy_enabled()
    listeners = [
        {"port": info["port"], "type": info["type"], "target_url": info["target_url"]}
        for info in sorted(_SERVERS.values(), key=lambda x: x["port"])
    ]
    return {
        "enabled": enabled,
        "running": bool(enabled and listeners),
        "mode": "python_plugin",
        "listeners": listeners,
        "last_error": _LAST_ERROR or None,
        "note": (
            "可选纯 Python 反代 302 插件运行中"
            if (enabled and listeners)
            else (
                "已启用但尚未配置有效 proxy_targets"
                if enabled
                else "默认关闭（零资源占用；按需设 REVERSE_PROXY_302_ENABLED=1 开启）"
            )
        ),
    }
