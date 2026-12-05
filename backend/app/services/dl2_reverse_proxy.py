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
import socket
import threading
import time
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
_REQ_HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
})
# httpx 默认自动解压 gzip/deflate/br，转发压缩响应时必须同步剥离 content-encoding 与 content-length；
# 未压缩的 HEAD / 206 透传响应则保留 Content-Length（仅剥离 _RESP_UNCOMPRESSED_HOP_BY_HOP）。
_HOP_BY_HOP = _REQ_HOP_BY_HOP | frozenset({"content-encoding"})
_RESP_UNCOMPRESSED_HOP_BY_HOP = _HOP_BY_HOP - frozenset({"content-length"})
RESERVED_PORTS = frozenset({5115, 8000})
_RESERVED_PORTS = RESERVED_PORTS
MAX_REVERSE_PROXY_BODY_BYTES = 50 * 1024 * 1024  # 50 MiB 请求体上限，防止大 POST OOM

_STATE_LOCK = threading.RLock()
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
    norm = normalize_proxy_target(target)
    target_url = str(norm.get("target_url") or "").strip().rstrip("/")
    target_type = str(norm.get("type") or "generic").strip().lower()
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
            from app.db.session import session_scope
            from app.services import dl2_redirect

            ua = str(request.headers.get("user-agent") or "")
            is_head = request.method.upper() == "HEAD"
            req_client_ip = (request.client.host if request.client else "") or ""

            def _resolve_sync():
                with session_scope(auto_commit=False) as db:
                    pb_opts = dl2_redirect.get_dl2_playback_options(db)
                    eff_quality = dl2_redirect.resolve_effective_quark_quality(
                        drive_key,
                        pb_opts,
                        client_ip=req_client_ip,
                        force_wan=True,
                    )
                    res = dl2_redirect.resolve_for_redirect(
                        db,
                        drive_key,
                        rel_path,
                        user_agent=ua,
                        is_head=is_head,
                        quality=eff_quality,
                    )
                    return res, pb_opts

            (link, _cache_state, _res_ms, _hop_ms), pb_opts = await asyncio.to_thread(_resolve_sync)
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
                # 夸克无界 Range 307 直连会被限速 ~100KB/s，回退走 Emby→/dl2/ 8MiB 窗口反代；
                # 转码流（.m3u8 / tv_streaming MP4）与 /dl2/ 主路由保持一致，直接放行 307
                if drive_key == "quark" or "quark.cn" in urlsplit(str(link.url or "")).netloc.lower():
                    force_px, _ = dl2_redirect.should_force_quark_windowed_proxy(
                        request.headers.get("range"),
                        is_head=False,
                        transport_mode=str(pb_opts.get("quark_intranet_transport") or "auto"),
                        is_m3u8=dl2_redirect.is_streaming_direct_link(link),
                    )
                    if force_px:
                        return None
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
            logger.warning("reverse_proxy upstream error target=%s err=%s", target_url, exc)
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
        await client.aclose()

    return Starlette(
        routes=[Route("/{path:path}", _proxy_handler, methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])],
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
    """将反代目标规整为统一规范字段（target_url + listen_addr），同时向下兼容旧 url / listen_port。"""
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


def reload_reverse_proxy() -> dict[str, Any]:
    """按配置热重载可选纯 Python 反代 302 插件（默认关闭时零开销立即返回）。"""
    global _LOOP, _THREAD, _LAST_ERROR
    with _STATE_LOCK:
        _stop_all_locked()
        _LAST_ERROR = ""
        if not is_reverse_proxy_enabled():
            return get_reverse_proxy_status()

        try:
            from app.db.session import session_scope
            from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config

            with session_scope(auto_commit=False) as db:
                cfg = load_dl302_config(get_or_create_dl302_setting(db))
        except Exception as exc:
            _LAST_ERROR = f"读取反代配置失败：{exc}"
            logger.warning("reverse_proxy load config failed: %s", exc)
            return get_reverse_proxy_status()

        raw_targets = list(cfg.get("proxy_targets") or [])
        networks = _parse_cidrs(cfg.get("intranet_cidrs"))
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
            scheme = urlsplit(url).scheme.lower()
            if port < 1024 or port > 65535 or port in _RESERVED_PORTS or port in seen_ports:
                skipped_reasons.append(f"非法或冲突端口({t.get('listen_addr') or raw_t.get('listen_port')})")
                continue
            if scheme not in ("http", "https"):
                skipped_reasons.append(f"非法目标地址({url or '空'})")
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
            asgi_app = _build_proxy_asgi_app(t, networks)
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


def get_reverse_proxy_status() -> dict[str, Any]:
    enabled = is_reverse_proxy_enabled()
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
                    "listening": is_listening,
                    "error": info.get("error"),
                }
            )
    running = bool(enabled and verified_count > 0)
    return {
        "enabled": enabled,
        "running": running,
        "mode": "python_plugin",
        "listeners": listeners,
        "last_error": last_error or None,
        "note": (
            f"可选纯 Python 反代 302 插件运行中（已校验监听 {verified_count}/{len(listeners)} 个端口）"
            if running
            else (
                f"反代启动异常：{last_error}"
                if (enabled and last_error)
                else (
                    "已启用但尚未配置有效 proxy_targets"
                    if enabled
                    else "默认关闭（零资源占用；按需设 REVERSE_PROXY_302_ENABLED=1 开启）"
                )
            )
        ),
    }
