"""v2.31.1: 自研多网盘 302 / 流式代理通道路由（`GET|HEAD /dl2/{drive}/{path:path}` + `GET /api/dl2/stats` + `GET /api/dl2/health` + `POST /api/dl2/resolve`）。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import os
import re
import secrets
import time
from typing import Any
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import require_permissions
from app.core.errors import ApiError
from app.core.net_safety import get_client_ip
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import SessionLocal, get_db
from app.services import dl2_reverse_proxy
from app.services.dl2_redirect import (
    DL2_DRIVE_SPECS,
    Dl2DisabledError,
    Dl2Error,
    dl2_adapter_cache,
    dl2_link_cache,
    dl2_stats,
    get_dl2_cache_ttl,
    get_dl2_playback_options,
    is_dl2_enabled,
    is_ip_intranet,
    normalize_dl2_path,
    probe_redirect_head_meta,
    resolve_for_redirect,
    schedule_next_episode_prewarm,
    warmup_dl2_adapters,
)
from app.services.dl2_stream_proxy import proxy_stream_response

# 挂在根路径：GET|HEAD /dl2/{drive}/{path:path}（不纳入 /api 前缀与 OpenAPI 冒烟）
router = APIRouter()

# 挂在 api_router（/api/dl2/stats & /api/dl2/health & /api/dl2/resolve）
stats_router = APIRouter()


class Dl2ResolveIn(BaseModel):
    drive: str = Field(min_length=1, max_length=32)
    path: str = Field(min_length=1, max_length=2048)
    user_agent: str = Field(default="", max_length=512)
    nocache: bool = False


_QUARK_BOUNDED_REDIRECT_MAX_BYTES = 64 * 1024 * 1024  # 64 MiB：夸克 CDN 实测 <=64MB 有界 Range 高速，无界 bytes=N- 限速 ~100KB/s
_SINGLE_BYTE_RANGE_RE = re.compile(r"^bytes=(\d+)-(\d*)$", re.IGNORECASE)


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


def _safe_header_value(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        text.encode("latin-1")
        return text
    except UnicodeEncodeError:
        return quote(text, safe="-_.")


@router.api_route("/dl2/{drive}/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
@router.api_route("/dl/{drive}/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
async def dl2_redirect_endpoint(
    drive: str,
    path: str,
    request: Request,
    nocache: int = Query(default=0),
    v: str | None = Query(default=None),
    q: str | None = Query(default=None),
    mode: str | None = Query(default=None),
    token: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    _ = v
    started = time.monotonic()
    drive_key = str(drive or "").strip().lower()
    is_head = str(getattr(request, "method", "GET") or "GET").upper() == "HEAD"
    try:
        if not is_dl2_enabled():
            raise Dl2DisabledError()
        playback_opts = get_dl2_playback_options(db)
        if str(playback_opts.get("token_state") or "") == "unknown":
            raise ApiError(
                code="DL2_CONFIG_UNAVAILABLE",
                message="播放鉴权配置暂时不可用，请稍后重试",
                http_status=503,
            )
        expected_token = str(playback_opts.get("dl2_url_token") or "").strip()
        if expected_token:
            provided_token = str(token or request.headers.get("x-dl2-token") or "").strip()
            if not provided_token or not secrets.compare_digest(provided_token, expected_token):
                raise ApiError(
                    code="DL2_TOKEN_INVALID",
                    message="播放直链鉴权 Token 无效或缺失",
                    http_status=403,
                )

        raw_q = str(q or "").strip().lower()
        if raw_q in {"original", "raw", "source"}:
            eff_quality = ""
        elif raw_q:
            eff_quality = raw_q
        elif drive_key in ("quark", "auto"):
            quark_play_mode = str(playback_opts.get("quark_play_mode") or "").strip().lower()
            if quark_play_mode not in {"all_streaming", "wan_streaming", "download"}:
                quark_play_mode = "wan_streaming" if bool(playback_opts.get("quark_wan_streaming_enabled")) else "download"
            if quark_play_mode == "all_streaming":
                client_ip = get_client_ip(request)
                if is_ip_intranet(client_ip, playback_opts.get("intranet_cidrs")):
                    eff_quality = str(playback_opts.get("quark_lan_default_quality") or "4k").strip().lower()
                else:
                    eff_quality = str(playback_opts.get("quark_wan_default_quality") or "super").strip().lower()
            elif quark_play_mode == "wan_streaming":
                client_ip = get_client_ip(request)
                if not is_ip_intranet(client_ip, playback_opts.get("intranet_cidrs")):
                    eff_quality = str(playback_opts.get("quark_wan_default_quality") or "super").strip().lower()
                else:
                    eff_quality = ""
            else:
                eff_quality = ""
        else:
            eff_quality = ""

        cache_ttl = get_dl2_cache_ttl()
        ua = str(request.headers.get("user-agent") or "")
        clean_path = normalize_dl2_path(path)
        overrides = getattr(request.app, "dependency_overrides", None) or {}
        if get_db in overrides:
            link, cache_state, resolve_ms, hop_ms = resolve_for_redirect(
                db,
                drive_key,
                clean_path,
                user_agent=ua,
                nocache=(int(nocache or 0) == 1),
                is_head=is_head,
                quality=eff_quality,
            )
        else:
            def _resolve_in_thread():
                with SessionLocal() as thread_db:
                    return resolve_for_redirect(
                        thread_db,
                        drive_key,
                        clean_path,
                        user_agent=ua,
                        nocache=(int(nocache or 0) == 1),
                        is_head=is_head,
                        quality=eff_quality,
                    )

            link, cache_state, resolve_ms, hop_ms = await asyncio.to_thread(_resolve_in_thread)

        elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
        dl2_stats.record_success(
            drive=drive_key,
            cache_hit=(cache_state in ("hit", "prewarm")),
            elapsed_ms=elapsed_ms,
            cache_state=cache_state,
            count_prewarm_hit=(not is_head),
        )
        if cache_state == "miss":
            dl2_stats.record_cold_miss(
                path=f"/{drive_key}/{clean_path}",
                resolve_ms=resolve_ms,
                hop_ms=hop_ms,
            )
        if not is_head and link.account_id > 0:
            schedule_next_episode_prewarm(
                drive_key=drive_key,
                clean_path=clean_path,
                account_id=link.account_id,
                user_agent=ua,
                quality=eff_quality,
            )
        effective_mode = str(link.mode or "redirect")
        transport_reason = ""
        is_m3u8_link = ".m3u8" in str(link.url or "").lower()
        is_streaming_link = is_m3u8_link or str(link.api_source or "") == "tv_streaming"
        is_quark_target = drive_key == "quark" or "quark.cn" in urlsplit(str(link.url or "")).netloc.lower()
        raw_mode_override = str(mode or "").strip().lower()
        if raw_mode_override == "302":
            eff_quark_transport = "redirect"
        elif raw_mode_override in {"auto", "redirect", "proxy"}:
            eff_quark_transport = raw_mode_override
        else:
            eff_quark_transport = str(playback_opts.get("quark_intranet_transport") or "auto")
        if is_quark_target:
            if effective_mode == "redirect":
                force_proxy, transport_reason = should_force_quark_windowed_proxy(
                    request.headers.get("range"),
                    is_head=is_head,
                    transport_mode=eff_quark_transport,
                    is_m3u8=is_streaming_link,
                )
                if force_proxy:
                    effective_mode = "proxy"
            elif raw_mode_override == "proxy" and not is_head:
                transport_reason = "quark-query-mode-proxy"
            if not is_head:
                dl2_stats.record_quark_playback(
                    api_source=str(link.api_source or ""),
                    transport="proxy" if effective_mode == "proxy" else "302",
                    fallback=(str(link.quality or "").strip().lower() == "fallback-raw"),
                )

        headers = {
            "Cache-Control": f"private, max-age={cache_ttl}",
            "X-DL2-Drive": drive_key,
            "X-DL2-Mode": effective_mode,
            "X-DL2-Fid": _safe_header_value(link.fid),
            "X-DL2-Cache": cache_state,
            "X-DL2-Elapsed-Ms": f"{elapsed_ms:.2f}",
            "X-DL2-Resolve-Ms": f"{resolve_ms:.2f}",
            "X-DL2-Hop-Ms": f"{hop_ms:.2f}",
        }
        if str(os.getenv("DL2_DEBUG_HEADERS", "0") or "").strip().lower() in {"1", "true", "yes", "on"}:
            headers["X-DL2-Account-Id"] = str(int(link.account_id or 0))
        if transport_reason:
            headers["X-DL2-Transport-Reason"] = transport_reason
        if link.quality:
            headers["X-DL2-Quality"] = _safe_header_value(link.quality)
        if link.api_source:
            headers["X-DL2-Api-Source"] = _safe_header_value(link.api_source)
        if effective_mode == "proxy":
            from app.services.dl2_redirect import record_dl2_auth_failure

            active_account = {"id": int(link.account_id or 0), "name": str(link.account_name or "")}

            def _evict_on_auth() -> None:
                aid = int(active_account["id"] or 0)
                if aid > 0:
                    dl2_adapter_cache.pop(aid)
                    record_dl2_auth_failure(
                        aid,
                        active_account["name"],
                        drive_key,
                        "upstream_proxy_401_403",
                    )
                    dl2_link_cache.evict_account_path(aid, clean_path)

            def _refresh_upstream() -> tuple[str, tuple[tuple[str, str], ...]]:
                old_id = int(active_account["id"] or 0)
                if old_id > 0:
                    dl2_link_cache.evict_account_path(old_id, clean_path)
                with SessionLocal() as fresh_db:
                    refreshed, _, _, _ = resolve_for_redirect(
                        fresh_db,
                        drive_key,
                        clean_path,
                        user_agent=ua,
                        nocache=True,
                        is_head=False,
                        quality=eff_quality,
                    )
                    active_account["id"] = int(refreshed.account_id or 0)
                    active_account["name"] = str(refreshed.account_name or "")
                    return refreshed.url, refreshed.upstream_headers

            return await proxy_stream_response(
                request,
                drive_key=drive_key,
                clean_path=clean_path,
                fid=link.fid,
                account_id=int(link.account_id or 0),
                upstream_url=link.url,
                upstream_headers=link.upstream_headers,
                extra_headers=headers,
                is_head=is_head,
                file_size=link.size,
                on_auth_error=_evict_on_auth,
                refresh_upstream=_refresh_upstream,
            )
        if is_head:
            is_m3u8 = ".m3u8" in str(link.url or "").lower()
            head_headers = dict(headers)
            if is_m3u8:
                head_headers["Content-Type"] = "application/vnd.apple.mpegurl"
            else:
                total_size, content_type = await asyncio.to_thread(
                    probe_redirect_head_meta,
                    link.url,
                    cached_size=link.size,
                    clean_path=clean_path,
                    user_agent=ua,
                )
                head_headers["Accept-Ranges"] = "bytes"
                head_headers["Content-Type"] = content_type
                if total_size is not None and total_size > 0:
                    head_headers["Content-Length"] = str(total_size)
            return Response(status_code=200, headers=head_headers)
        return RedirectResponse(url=link.url, status_code=307, headers=headers)
    except Dl2Error as exc:
        elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
        dl2_stats.record_error(drive=drive_key, code=exc.code, elapsed_ms=elapsed_ms)
        raise ApiError(
            code=exc.code,
            message=exc.message,
            http_status=exc.http_status,
            detail=exc.detail,
        ) from exc


@stats_router.get("/stats", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl2_stats(db: Session = Depends(get_db)) -> dict[str, Any]:
    """自研 /dl2/ 通道进程内运行指标（含 8 大网盘规格、片头片尾快缓、warm_hit_ratio 与多号选路健康指标）。"""
    from sqlalchemy import select
    from app.models.drive_account import DriveAccount
    from app.services.dl2_redirect import dl2_account_router, get_dl2_routing_policy

    snap = dl2_stats.snapshot()
    if isinstance(db, Session):
        strategy, prefer_cached = get_dl2_routing_policy(db)
        enabled_accs = list(
            db.execute(select(DriveAccount).where(DriveAccount.enabled.is_(True)).order_by(DriveAccount.id.asc()))
            .scalars()
            .all()
        )
        snap["routing"] = dl2_account_router.snapshot(
            strategy=strategy,
            prefer_cached=prefer_cached,
            db_accounts=enabled_accs,
        )
    else:
        snap["routing"] = dl2_account_router.snapshot()
    return snap


@stats_router.get("/health", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl2_health(db: Session = Depends(get_db)) -> dict[str, Any]:
    """自研 /dl2/ 通道健康探针并预热已配置网盘的适配器实例缓存。"""
    return warmup_dl2_adapters(db)


@stats_router.get("/reverse-proxy/status", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl2_reverse_proxy_status() -> dict[str, Any]:
    """v2.33.0: 查询可选纯 Python 反代 302 插件运行状态（默认关闭零开销）。"""
    return dl2_reverse_proxy.get_reverse_proxy_status()


@stats_router.post("/reverse-proxy/reload", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl2_reverse_proxy_reload() -> dict[str, Any]:
    """v2.33.0: 热重载可选纯 Python 反代 302 插件监听器。"""
    return dl2_reverse_proxy.reload_reverse_proxy()


@stats_router.post("/resolve", dependencies=[Depends(require_permissions(TASK_READ))])
def post_dl2_resolve(
    payload: Dl2ResolveIn,
    include_account: int = Query(default=0, ge=0, le=1),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """v2.31.1: 标准直链解析 API（默认不暴露账号名，附带 expires_in / expires_at，绝不透出上游 Cookie）。"""
    drive_key = str(payload.drive or "").strip().lower()
    try:
        if not is_dl2_enabled():
            raise Dl2DisabledError()
        clean_path = normalize_dl2_path(payload.path)
        link, cache_state, resolve_ms, hop_ms = resolve_for_redirect(
            db,
            drive_key,
            clean_path,
            user_agent=str(payload.user_agent or ""),
            nocache=bool(payload.nocache),
            is_head=False,
        )
        encoded_path = "/".join(quote(seg, safe="-._~") for seg in clean_path.split("/"))
        proxy_url = f"/dl2/{drive_key}/{encoded_path}"
        playback_opts = get_dl2_playback_options(db)
        url_token = str(playback_opts.get("dl2_url_token") or "").strip()
        if url_token:
            proxy_url = f"{proxy_url}?token={quote(url_token, safe='')}"
        now_ts = time.time()
        spec = DL2_DRIVE_SPECS.get(drive_key)
        fallback_ttl = min(get_dl2_cache_ttl(), spec.default_ttl if spec else 600)
        exp_ts = float(link.expires_at or 0.0)
        if exp_ts <= now_ts:
            exp_ts = now_ts + fallback_ttl
        expires_in = max(1, int(exp_ts - now_ts))
        expires_at = datetime.fromtimestamp(exp_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        body: dict[str, Any] = {
            "ok": True,
            "drive": drive_key,
            "mode": link.mode,
            "url": link.url if link.mode == "redirect" else proxy_url,
            "proxy_url": proxy_url,
            "headers_required": link.mode == "proxy",
            "fid": link.fid,
            "account_id": int(link.account_id or 0),
            "expires_in": expires_in,
            "expires_at": expires_at,
            "cache_state": cache_state,
            "resolve_ms": resolve_ms,
            "hop_ms": hop_ms,
        }
        if int(include_account or 0) == 1:
            body["account_name"] = link.account_name
        return body
    except Dl2Error as exc:
        raise ApiError(
            code=exc.code,
            message=exc.message,
            http_status=exc.http_status,
            detail=exc.detail,
        ) from exc
