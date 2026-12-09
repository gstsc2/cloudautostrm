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

from app.api.routes import dl2_edge
from app.core.deps import require_permissions
from app.core.errors import ApiError
from app.core.net_safety import get_client_ip
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import engine as db_engine, get_db, session_scope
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
    is_streaming_direct_link,
    normalize_dl2_path,
    build_rfc5987_content_disposition,
    probe_redirect_head_meta,
    resolve_effective_quark_quality,
    resolve_for_redirect,
    resolve_for_redirect_in_fresh_session,
    schedule_next_episode_prewarm,
    should_force_quark_windowed_proxy,
    verify_dl2_anchor,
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


def _noop_db() -> Session | None:
    """P1-2 (B-03): 高频播放路由不通过 Depends(get_db) 预占连接池，按需使用短 session_scope 并立即归还。"""
    return None


def _run_with_request_db(request: Request, explicit_db: Session | None, fn: Any) -> Any:
    """兼容单测显式传 db 或 app.dependency_overrides[get_db]，生产走短 session_scope 用完即关。"""
    if explicit_db is not None:
        return fn(explicit_db)
    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
    override_fn = overrides.get(get_db)
    if callable(override_fn):
        res = override_fn()
        if hasattr(res, "__next__"):
            try:
                test_db = next(res)
                return fn(test_db)
            finally:
                next(res, None)
        return fn(res)
    with session_scope(auto_commit=False) as sdb:
        return fn(sdb)


def _safe_header_value(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        text.encode("latin-1")
        return text
    except UnicodeEncodeError:
        return quote(text, safe="-_.")


_ANCHOR_PARAM_RE = re.compile(r"^[A-Za-z0-9._:@~-]{1,128}$")


def _sanitize_anchor_param(raw: str | None) -> str | None:
    text = str(raw or "").strip()
    if not text or not _ANCHOR_PARAM_RE.match(text):
        return None
    return text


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
    edge_ticket: str | None = Query(default=None),
    fid: str | None = Query(default=None),
    pc: str | None = Query(default=None),
    aid: int | None = Query(default=None),
    sz: int | None = Query(default=None),
    sig: str | None = Query(default=None),
    db: Session | None = Depends(_noop_db),
):
    _ = v
    started = time.monotonic()
    drive_key = str(drive or "").strip().lower()
    is_head = str(getattr(request, "method", "GET") or "GET").upper() == "HEAD"
    try:
        if not is_dl2_enabled():
            raise Dl2DisabledError()

        overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
        use_override_db = (db is not None) or (get_db in overrides)

        if use_override_db:
            playback_opts = _run_with_request_db(request, db, get_dl2_playback_options)
        else:
            from app.services.dl2_redirect_parts.pool_cache import run_in_dl2_playback_pool
            from app.services.dl2_redirect_parts.router import get_cached_dl2_playback_options_fast

            playback_opts = get_cached_dl2_playback_options_fast()
            if playback_opts is None:
                def _load_playback_opts() -> dict[str, Any]:
                    with session_scope(auto_commit=False) as sdb:
                        return get_dl2_playback_options(sdb)

                playback_opts = await run_in_dl2_playback_pool(_load_playback_opts)

        if str(playback_opts.get("token_state") or "") == "unknown":
            raise ApiError(
                code="DL2_CONFIG_UNAVAILABLE",
                message="播放鉴权配置暂时不可用，请稍后重试",
                http_status=503,
            )
        # P2-2 (M-18): FastAPI 路由已解码 {path:path} 一次，此处 decode=False 且下游 already_decoded=True 防双重/三重 unquote
        clean_path = normalize_dl2_path(path, decode=False)
        expected_token = str(playback_opts.get("dl2_url_token") or "").strip()
        edge_allowed_drives: set[str] | None = None
        if expected_token:
            provided_token = str(token or request.headers.get("x-dl2-token") or "").strip()
            token_ok = bool(provided_token and secrets.compare_digest(provided_token, expected_token))
            if not token_ok and edge_ticket:
                from app.services.edge_gateway import verify_edge_fallback_ticket

                if use_override_db:
                    ticket_ok, edge_allowed_drives = _run_with_request_db(
                        request,
                        db,
                        lambda sdb: verify_edge_fallback_ticket(
                            edge_ticket,
                            drive_key=drive_key,
                            clean_path=clean_path,
                            url_token=expected_token,
                            db=sdb,
                        ),
                    )
                else:
                    from app.services.dl2_redirect_parts.pool_cache import run_in_dl2_playback_pool

                    ticket_ok, edge_allowed_drives = await run_in_dl2_playback_pool(
                        lambda: verify_edge_fallback_ticket(
                            edge_ticket,
                            drive_key=drive_key,
                            clean_path=clean_path,
                            url_token=expected_token,
                            db_engine=db_engine,
                        )
                    )
                token_ok = bool(ticket_ok)
            if not token_ok:
                raise ApiError(
                    code="DL2_TOKEN_INVALID",
                    message="播放直链鉴权 Token 无效或缺失",
                    http_status=403,
                )

        client_ip = get_client_ip(request)
        eff_quality = resolve_effective_quark_quality(
            drive_key,
            playback_opts,
            client_ip=client_ip,
            explicit_quality=q,
        )

        cache_ttl = get_dl2_cache_ttl()
        ua = str(request.headers.get("user-agent") or "")
        # v2.50.0 (B-01/B-02/M-03/M-04): 严格校验 HMAC 签名锚点，未签名或篡改一律静默丢弃回退 DB 路径查表
        clean_hint_fid, clean_hint_pc, clean_hint_aid, clean_hint_size, hint_verified = verify_dl2_anchor(
            drive_key=drive_key,
            clean_path=clean_path,
            fid=_sanitize_anchor_param(fid),
            pick_code=_sanitize_anchor_param(pc) or "",
            account_id=aid,
            file_size=sz,
            sig=sig,
            url_token=expected_token,
        )
        refresh_bind: Any = db_engine
        if use_override_db:
            def _resolve_with_override(sdb: Session):
                nonlocal refresh_bind
                refresh_bind = sdb.get_bind()
                return resolve_for_redirect(
                    sdb,
                    drive_key,
                    clean_path,
                    user_agent=ua,
                    client_ip=client_ip,
                    nocache=(int(nocache or 0) == 1),
                    is_head=is_head,
                    quality=eff_quality,
                    already_decoded=True,
                    hint_fid=clean_hint_fid,
                    hint_pick_code=clean_hint_pc,
                    hint_account_id=clean_hint_aid,
                    hint_size=clean_hint_size,
                    hint_trusted=hint_verified,
                    allowed_drive_keys=edge_allowed_drives,
                )

            link, cache_state, resolve_ms, hop_ms = _run_with_request_db(request, db, _resolve_with_override)
        else:
            from app.services.dl2_redirect_parts.pool_cache import async_probe_gate, run_in_dl2_playback_pool

            def _resolve_in_thread():
                return resolve_for_redirect_in_fresh_session(
                    db_engine,
                    drive_key,
                    clean_path,
                    user_agent=ua,
                    client_ip=client_ip,
                    nocache=(int(nocache or 0) == 1),
                    is_head=is_head,
                    quality=eff_quality,
                    already_decoded=True,
                    hint_fid=clean_hint_fid,
                    hint_pick_code=clean_hint_pc,
                    hint_account_id=clean_hint_aid,
                    hint_size=clean_hint_size,
                    hint_trusted=hint_verified,
                    allowed_drive_keys=edge_allowed_drives,
                )

            async with async_probe_gate(ua, is_head=is_head):
                link, cache_state, resolve_ms, hop_ms = await run_in_dl2_playback_pool(_resolve_in_thread)

        # P0-R1 (M-02): 主解析出口二次核验实际落点账号所属网盘严格处于边缘节点白名单内
        if edge_allowed_drives is not None and int(link.account_id or 0) > 0:
            from app.services.edge_gateway import verify_edge_resolved_account_drive

            if use_override_db:
                drive_ok, actual_dkey = _run_with_request_db(
                    request,
                    db,
                    lambda sdb: verify_edge_resolved_account_drive(
                        int(link.account_id),
                        edge_allowed_drives,
                        db=sdb,
                    ),
                )
            else:
                from app.services.dl2_redirect_parts.pool_cache import run_in_dl2_playback_pool

                drive_ok, actual_dkey = await run_in_dl2_playback_pool(
                    lambda: verify_edge_resolved_account_drive(
                        int(link.account_id),
                        edge_allowed_drives,
                        db_engine=refresh_bind,
                    )
                )
            if not drive_ok:
                raise Dl2Error(
                    "EDGE_DRIVE_FORBIDDEN",
                    f"安全拦截：实际解析落点网盘「{actual_dkey or 'unknown'}」不在该边缘节点白名单内",
                    http_status=403,
                )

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
                client_ip=client_ip,
            )
        effective_mode = str(link.mode or "redirect")
        transport_reason = ""
        is_streaming_link = is_streaming_direct_link(link)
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
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
            "X-DL2-Drive": drive_key,
            "X-DL2-Mode": effective_mode,
            "X-DL2-Fid": _safe_header_value(link.fid),
            "X-DL2-Cache": cache_state,
            "X-DL2-Elapsed-Ms": f"{elapsed_ms:.2f}",
            "X-DL2-Resolve-Ms": f"{resolve_ms:.2f}",
            "X-DL2-Hop-Ms": f"{hop_ms:.2f}",
        }
        if not is_streaming_link:
            headers["Content-Disposition"] = build_rfc5987_content_disposition(clean_path)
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
                    from app.services.dl2_redirect_parts.pool_cache import evict_account_adapter_everywhere
                    from app.services.dl2_redirect_parts.primitives import DL2_SUPPORTED

                    evict_account_adapter_everywhere(
                        aid,
                        drive_type=DL2_SUPPORTED.get(drive_key),
                        account_name=active_account["name"],
                    )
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
                refreshed, _, _, _ = resolve_for_redirect_in_fresh_session(
                    refresh_bind,
                    drive_key,
                    clean_path,
                    user_agent=ua,
                    client_ip=client_ip,
                    nocache=True,
                    is_head=False,
                    quality=eff_quality,
                    already_decoded=True,
                    hint_fid=clean_hint_fid,
                    hint_pick_code=clean_hint_pc,
                    hint_account_id=clean_hint_aid,
                    hint_size=clean_hint_size,
                    hint_trusted=hint_verified,
                    allowed_drive_keys=edge_allowed_drives,
                )
                # P0-R1 (M-02): 流式代理刷链出口二次核验实际落点账号所属网盘严格处于白名单内
                if edge_allowed_drives is not None and int(refreshed.account_id or 0) > 0:
                    from app.services.edge_gateway import verify_edge_resolved_account_drive

                    drive_ok, actual_dkey = verify_edge_resolved_account_drive(
                        int(refreshed.account_id),
                        edge_allowed_drives,
                        db_engine=refresh_bind,
                    )
                    if not drive_ok:
                        raise Dl2Error(
                            "EDGE_DRIVE_FORBIDDEN",
                            f"安全拦截：实际解析落点网盘「{actual_dkey or 'unknown'}」不在该边缘节点白名单内",
                            http_status=403,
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
                proxy_url=str(getattr(link, "proxy_url", "") or ""),
            )
        if is_head:
            is_m3u8 = ".m3u8" in str(link.url or "").lower()
            head_headers = dict(headers)
            if is_m3u8:
                head_headers["Content-Type"] = "application/vnd.apple.mpegurl"
            else:
                from app.services.dl2_redirect_parts.pool_cache import run_in_dl2_playback_pool

                total_size, content_type = await run_in_dl2_playback_pool(
                    lambda: probe_redirect_head_meta(
                        link.url,
                        cached_size=link.size,
                        clean_path=clean_path,
                        user_agent=ua,
                        drive_key=drive_key,
                        fid=str(link.fid or ""),
                    )
                )
                head_headers["Accept-Ranges"] = "bytes"
                head_headers["Content-Type"] = content_type
                if total_size is not None and total_size > 0:
                    head_headers["Content-Length"] = str(total_size)
            return Response(status_code=200, headers=head_headers)
        return RedirectResponse(url=link.url, status_code=302, headers=headers)
    except Dl2Error as exc:
        elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
        dl2_stats.record_error(
            drive=drive_key,
            code=exc.code,
            elapsed_ms=elapsed_ms,
            http_status=exc.http_status,
            detail=(exc.detail or exc.message),
        )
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
    from app.extensions.runtime.drive_op import playback_probe_shield
    from app.services.edge_gateway import snapshot_edge_gateway_telemetry
    from app.services.playback_sync import get_app_role

    snap["probe_shield"] = playback_probe_shield.stats()
    snap["app_role"] = get_app_role()
    snap["edge_gateway"] = snapshot_edge_gateway_telemetry()
    return snap


class Dl2InternalSyncIn(BaseModel):
    reload_reverse_proxy: bool = False
    clear_dl2_cache: bool = False
    clear_head_cache: bool = False
    accel_only: bool = False
    account_id: int | None = None
    drive_type: str | None = None
    account_name: str | None = None
    old_account_name: str | None = None
    account_deleted: bool = False
    invalidate_accounts: bool = False
    accounts: list[dict[str, Any]] | None = None


def _ensure_loopback_request(request: Request) -> None:
    from app.core.errors import forbidden

    host = str(getattr(getattr(request, "client", None), "host", "") or "").strip()
    if host not in {"127.0.0.1", "::1", "localhost", "testclient"}:
        raise forbidden("AUTH_FORBIDDEN", "仅允许本机回环调用")


@stats_router.get("/internal/health", include_in_schema=False)
def get_dl2_internal_health(request: Request) -> dict[str, Any]:
    """v2.46.1: 供控制面 /api/health/probes 回环探测独立播放进程 :8001 真实健康态（Nginx 已封锁外网访问）。"""
    _ensure_loopback_request(request)
    from app.extensions.runtime.drive_op import playback_probe_shield
    from app.services.edge_gateway import snapshot_edge_gateway_telemetry
    from app.services.playback_sync import get_app_role, playback_state_watcher

    rp_status = dl2_reverse_proxy.get_reverse_proxy_status()
    rp_enabled = bool(rp_status.get("enabled"))
    rp_listeners = rp_status.get("listeners") or []
    rp_listening_cnt = sum(1 for item in rp_listeners if bool(item.get("listening")))
    rp_err = str(rp_status.get("last_error") or "").strip()
    rp_ok = (not rp_enabled) or ((not rp_err) and (len(rp_listeners) == 0 or rp_listening_cnt == len(rp_listeners)))
    return {
        "ok": bool(is_dl2_enabled() and rp_ok),
        "role": str(getattr(getattr(request.app, "state", None), "app_role", None) or get_app_role()),
        "dl2_enabled": is_dl2_enabled(),
        "drive_count": len(DL2_DRIVE_SPECS),
        "reverse_proxy": rp_status,
        "probe_shield": playback_probe_shield.stats(),
        "watcher": playback_state_watcher.status(),
        "edge_gateway": snapshot_edge_gateway_telemetry(),
    }


@stats_router.post("/internal/sync", include_in_schema=False)
def post_dl2_internal_sync(payload: Dl2InternalSyncIn, request: Request) -> dict[str, Any]:
    """v2.46.1: 供控制面回环推送配置/账号变更至播放面 :8001，实现秒级缓存失效与反代重载。"""
    _ensure_loopback_request(request)
    from app.services.playback_sync import apply_local_playback_invalidation

    return apply_local_playback_invalidation(
        reload_reverse_proxy=bool(payload.reload_reverse_proxy),
        clear_dl2_cache=bool(payload.clear_dl2_cache),
        clear_head_cache=bool(payload.clear_head_cache),
        accel_only=bool(payload.accel_only),
        account_id=payload.account_id,
        drive_type=payload.drive_type,
        account_name=payload.account_name,
        old_account_name=payload.old_account_name,
        account_deleted=bool(payload.account_deleted),
        invalidate_accounts=bool(payload.invalidate_accounts),
        accounts=payload.accounts,
    )


@stats_router.get("/health", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl2_health(db: Session = Depends(get_db)) -> dict[str, Any]:
    """自研 /dl2/ 通道健康探针并预热已配置网盘的适配器实例缓存。"""
    return warmup_dl2_adapters(db)


@stats_router.get("/reverse-proxy/status", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl2_reverse_proxy_status() -> dict[str, Any]:
    """v2.33.0: 查询可选纯 Python 反代 302 插件运行状态（双进程控制面透传查询 :8001 真实监听态）。"""
    from app.services.playback_sync import is_control_with_split_playback, probe_playback_process

    if is_control_with_split_playback():
        probe = probe_playback_process(timeout=2.0)
        data = probe.get("data") if isinstance(probe.get("data"), dict) else {}
        rp = data.get("reverse_proxy") if isinstance(data.get("reverse_proxy"), dict) else None
        if rp is not None:
            return rp
        return {
            "enabled": dl2_reverse_proxy.is_reverse_proxy_enabled(),
            "env_mode": dl2_reverse_proxy.get_reverse_proxy_env_mode(),
            "running": False,
            "mode": "python_plugin",
            "listeners": [],
            "metrics": {},
            "last_error": str(probe.get("error") or "独立播放进程 :8001 暂不可达"),
            "note": f"无法获取播放面 :8001 反代状态：{probe.get('error') or '不可达'}",
        }
    return dl2_reverse_proxy.get_reverse_proxy_status()


@stats_router.post("/reverse-proxy/reload", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl2_reverse_proxy_reload() -> dict[str, Any]:
    """v2.33.0: 热重载可选纯 Python 反代 302 插件监听器（双进程控制面转发 :8001 执行，避免 :8000 抢绑端口）。"""
    from app.services.playback_sync import is_control_with_split_playback, notify_playback_sync

    if is_control_with_split_playback():
        ok_sync = notify_playback_sync(reload_reverse_proxy=True)
        status_obj = dict(get_dl2_reverse_proxy_status() or {})
        if not ok_sync:
            warn_msg = "通知播放面 :8001 重载超时或失败（播放面将在 5s 内自动轮询收敛）"
            status_obj["reload_notified"] = False
            status_obj["last_error"] = status_obj.get("last_error") or warn_msg
            existing_note = str(status_obj.get("note") or "").strip()
            status_obj["note"] = f"{warn_msg}；{existing_note}" if existing_note else warn_msg
        return status_obj
    return dl2_reverse_proxy.reload_reverse_proxy()


@stats_router.post("/resolve", dependencies=[Depends(require_permissions(TASK_READ))])
async def post_dl2_resolve(
    payload: Dl2ResolveIn,
    request: Request,
    include_account: int = Query(default=0, ge=0, le=1),
    db: Session | None = Depends(_noop_db),
) -> dict[str, Any]:
    """v2.31.1: 标准直链解析 API（默认不暴露账号名，附带 expires_in / expires_at，绝不透出上游 Cookie）。"""
    drive_key = str(payload.drive or "").strip().lower()
    try:
        if not is_dl2_enabled():
            raise Dl2DisabledError()
        clean_path = normalize_dl2_path(payload.path)
        overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
        use_override_db = (db is not None) or (get_db in overrides)
        if use_override_db:
            def _resolve_and_opts(sdb: Session):
                res = resolve_for_redirect(
                    sdb,
                    drive_key,
                    clean_path,
                    user_agent=str(payload.user_agent or ""),
                    nocache=bool(payload.nocache),
                    is_head=False,
                    already_decoded=True,
                )
                opts = get_dl2_playback_options(sdb)
                return res, opts

            (link, cache_state, resolve_ms, hop_ms), playback_opts = _run_with_request_db(
                request, db, _resolve_and_opts
            )
        else:
            def _resolve_short():
                res = resolve_for_redirect_in_fresh_session(
                    db_engine,
                    drive_key,
                    clean_path,
                    user_agent=str(payload.user_agent or ""),
                    nocache=bool(payload.nocache),
                    is_head=False,
                    already_decoded=True,
                )
                with session_scope(auto_commit=False) as sdb:
                    opts = get_dl2_playback_options(sdb)
                return res, opts

            (link, cache_state, resolve_ms, hop_ms), playback_opts = await asyncio.to_thread(_resolve_short)
        encoded_path = "/".join(quote(seg, safe="-._~") for seg in clean_path.split("/"))
        proxy_url = f"/dl2/{drive_key}/{encoded_path}"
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


stats_router.include_router(dl2_edge.router, prefix="/edge", tags=["dl2-edge"])
