"""v2.30.0 自研多网盘真 302 通道 `/dl2/{drive}/{path}` 核心直链解析与 façade 聚合层。

说明：基础缓存/统计、多号路由/告警、异步预热已拆分至 `dl2_redirect_parts/`，
本模块保留 8 盘核心链接解析与全部历史符号 re-export，确保 100% 向后兼容。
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

from app.services.dl2_redirect_parts.primitives import (
    DL2_DRIVE_SPECS,
    DL2_DRIVE_TYPE_TO_KEY,
    DL2_NON_REDIRECTABLE,
    DL2_SUPPORTED,
    DirectLink,
    Dl2DisabledError,
    Dl2DriveNotRedirectableError,
    Dl2DriveUnsupportedError,
    Dl2Error,
    Dl2InvalidPathError,
    Dl2NoAccountError,
    Dl2PathNotFoundError,
    Dl2QuarkStreamingUnavailableError,
    Dl2UpstreamError,
    Dl2DriveSpec,
    _AUTH_EVICT_KEYWORDS,
    _AdapterTTLCache,
    _CONTENT_RANGE_TOTAL_RE,
    _Dl2StatsCollector,
    _InFlightCall,
    _MEDIA_MIME_BY_EXT,
    _MemoryTTLCache,
    _NOT_FOUND_KEYWORDS,
    _QUARK_BOUNDED_REDIRECT_MAX_BYTES,
    _SINGLE_BYTE_RANGE_RE,
    _STRM_DL_RE,
    _SingleFlight,
    _URL_SCRUB_RE,
    _compute_link_expires_at,
    _parse_url_expiry,
    dl2_adapter_cache,
    dl2_link_cache,
    dl2_negative_cache,
    dl2_single_flight,
    dl2_stats,
    get_dl2_cache_ttl,
    get_dl2_prewarm_limit,
    guess_media_content_type,
    is_dl2_enabled,
    is_dl2_prewarm_enabled,
    is_streaming_direct_link,
    normalize_dl2_path,
    build_rfc5987_content_disposition,
    clear_head_meta_cache,
    probe_redirect_head_meta,
    resolve_effective_quark_quality,
    resolve_dl2_drive_key,
    sanitize_dl2_anchor_param,
    should_force_quark_windowed_proxy,
    sign_dl2_anchor,
    verify_dl2_anchor,
)
from app.services.dl2_redirect_parts.router import (
    _AUTH_ALERT_LOCK,
    _AUTH_ALERT_THRESHOLD,
    _AUTH_ALERT_WINDOW_SEC,
    _AUTH_FAIL_TIMESTAMPS,
    _AUTH_LAST_ALERT_AT,
    _AccountRouteState,
    _DL2_PLAYBACK_OPTS_CACHE,
    _DL2_ROUTE_POLICY_CACHE,
    _DL2_ROUTE_POLICY_LOCK,
    _Dl2AccountRouter,
    _RATE_OR_AUTH_COOLDOWN_TOKENS,
    _VIP_LIMIT_TOKENS,
    _auth_alert_cooldown_sec,
    _dispatch_dl2_auth_alert_async,
    dl2_account_router,
    get_account_dl2_weight,
    get_dl2_playback_options,
    get_dl2_routing_policy,
    invalidate_dl2_routing_policy_cache,
    is_ip_intranet,
    record_dl2_auth_failure,
    record_dl2_auth_success,
    reset_dl2_auth_alert_state,
)
from app.services.dl2_redirect_parts.prewarm import (
    _NAT_SPLIT_RE,
    _NEXT_EP_LOCK,
    _NEXT_EP_RECENT,
    _VIDEO_EXT_SET,
    _natural_key,
    extract_dl2_prewarm_targets,
    find_next_episode_path,
    prewarm_dl2_targets_sync,
    prewarm_dl2_urls_async,
    schedule_next_episode_prewarm,
)

logger = logging.getLogger(__name__)

# v2.21 R2-136 ①：模块级连接复用 Session，消除二跳 CDN 探测的 TCP+TLS 握手成本（~150-200ms）
_HOP_SESSION = requests.Session()
_HOP_HTTP_ADAPTER = HTTPAdapter(pool_connections=8, pool_maxsize=16, max_retries=0)
_HOP_SESSION.mount("http://", _HOP_HTTP_ADAPTER)
_HOP_SESSION.mount("https://", _HOP_HTTP_ADAPTER)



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


def _lookup_cached_meta_full(db: Session, account_id: int, candidates: list[str]) -> tuple[str | None, bool, int, str]:
    """只读查现有 lsdir 缓存作 fid/size/pick_code 提示；返回 (fid, is_dir, size, pick_code)。"""
    row = (
        db.execute(
            select(
                DriveAccountLsdirCache.fid,
                DriveAccountLsdirCache.is_dir,
                DriveAccountLsdirCache.size,
                DriveAccountLsdirCache.pick_code,
            ).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.full_path.in_(candidates),
            )
        )
        .first()
    )
    if row is None:
        return None, False, 0, ""
    fid, is_dir, size, pick_code = row
    return (
        (str(fid).strip() if fid else None),
        bool(is_dir),
        int(size or 0),
        str(pick_code or "").strip(),
    )


def _lookup_cached_meta(db: Session, account_id: int, candidates: list[str]) -> tuple[str | None, bool, int]:
    """只读查现有 lsdir 缓存作 fid/size 提示；返回 (fid, is_dir, size)。"""
    fid, is_dir, size, _pc = _lookup_cached_meta_full(db, account_id, candidates)
    return fid, is_dir, size


def _lookup_meta_with_optional_db(
    db: Session | None,
    account_id: int,
    candidates: list[str],
    *,
    session_bind: Any = None,
) -> tuple[str | None, bool, int, str]:
    """允许解耦短会话模式（db=None）按需开 <2ms 短会话查单号缓存元数据，避免长持连接。"""
    if db is not None:
        return _lookup_cached_meta_full(db, account_id, candidates)
    from app.db.session import session_scope

    with session_scope(bind=session_bind, auto_commit=False) as short_db:
        return _lookup_cached_meta_full(short_db, account_id, candidates)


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


def _get_or_init_adapter(account: Any, drive_key: str, drive_type: str) -> Any:
    """v2.30.0 / v2.38.0 / v2.54.0: 按 account_id 加锁复用受支持真 302 网盘的已初始化适配器实例（maxsize=256, TTL=900s），优先使用预解密快照零重复 Fernet 开销。"""
    from app.services.dl2_redirect_parts.pool_cache import AccountPlayMeta

    account_id = int(account.id)
    cached = dl2_adapter_cache.get(account_id)
    if cached is not None and getattr(cached, "is_active", False):
        return cached

    with _get_adapter_init_lock(account_id):
        cached = dl2_adapter_cache.get(account_id)
        if cached is not None and getattr(cached, "is_active", False):
            return cached

        if isinstance(account, AccountPlayMeta):
            runtime_config = dict(account.runtime_config)
            runtime_cookie = account.runtime_cookie
        else:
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
        dl2_adapter_cache.set(account_id, adapter, ttl_seconds=900.0)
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
    db: Session | None,
    account: DriveAccount,
    drive_key: str,
    clean_path: str,
    *,
    user_agent: str = "",
    cached_fid: str | None = None,
    cached_size: int = 0,
    cached_pick_code: str = "",
    fid_from_hint: bool = False,
    candidates: list[str] | None = None,
    _retry_after_evict: bool = True,
    quality: str = "",
    quark_download_api: str = "",
    quark_allow_raw_fallback: bool = True,
    session_bind: Any = None,
    meta_already_checked: bool = False,
) -> DirectLink:
    spec = DL2_DRIVE_SPECS.get(drive_key)
    if spec is None:
        raise Dl2DriveUnsupportedError(drive_key)
    account_id = int(account.id)
    adapter = _get_or_init_189_adapter(account) if drive_key == "189" else _get_or_init_adapter(account, drive_key, spec.drive_type)
    cand_list = candidates if candidates is not None else _candidate_drive_paths(account, clean_path)

    if cached_fid is None and not meta_already_checked:
        cached_fid, is_dir, found_size, found_pc = _lookup_meta_with_optional_db(
            db, account_id, cand_list, session_bind=session_bind
        )
        if not cached_size and found_size:
            cached_size = found_size
        if not cached_pick_code and found_pc:
            cached_pick_code = found_pc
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
                from app.services.dl2_redirect_parts.pool_cache import evict_account_adapter_everywhere

                evict_account_adapter_everywhere(
                    account_id,
                    drive_type=str(getattr(account, "drive_type", "") or ""),
                    account_name=str(getattr(account, "name", "") or ""),
                )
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
        acc_proxy_url = str(getattr(account, "proxy_url", "") or "").strip()
        if not acc_proxy_url:
            rt_cfg = getattr(account, "runtime_config", None)
            if isinstance(rt_cfg, dict):
                acc_proxy_url = str(rt_cfg.get("proxy_url") or "").strip()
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
            proxy_url=acc_proxy_url,
        )

    # 123pan Web download_info 需要 etag/s3KeyFlag/size，但 123 OpenAPI V2 与其余 ID 型网盘支持 fid 直取 O(1) 加速
    pan123_openapi_fast = bool(
        drive_key == "123"
        and hasattr(adapter, "_has_openapi_credentials")
        and adapter._has_openapi_credentials()
    )
    can_fast_fid = bool(
        cached_fid
        and (drive_key != "123" or pan123_openapi_fast)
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
                elif drive_key == "115" and cached_pick_code:
                    # v2.46.1 / v2.47.0: 直传缓存或 URL 锚点 pick_code 跳过 /files/get_info，省掉 50% 115 上游起播 API
                    try:
                        raw_url = str(
                            adapter.get_download_url_by_fid(cached_fid, user_agent=user_agent, pickcode=cached_pick_code) or ""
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
                    cached_pick_code=cached_pick_code,
                    fid_from_hint=fid_from_hint,
                    candidates=cand_list,
                    _retry_after_evict=False,
                    quality=quality,
                    quark_download_api=quark_download_api,
                    quark_allow_raw_fallback=quark_allow_raw_fallback,
                    session_bind=session_bind,
                    meta_already_checked=True,
                )
            elif fid_from_hint:
                # v2.50.0 (M-13) / B-02: 适配器返回空串而非抛异常时，同样触发 DB 最新 fid/pick_code 自愈重查
                db_fid, db_is_dir, db_size, db_pc = _lookup_meta_with_optional_db(
                    db, account_id, cand_list, session_bind=session_bind
                )
                if db_is_dir:
                    raise Dl2PathNotFoundError("目标路径为目录，非可播放文件")
                if db_fid and (db_fid != cached_fid or (db_pc and db_pc != cached_pick_code)):
                    return _resolve_drive_link(
                        db,
                        account,
                        drive_key,
                        clean_path,
                        user_agent=user_agent,
                        cached_fid=db_fid,
                        cached_size=db_size or cached_size,
                        cached_pick_code=db_pc,
                        fid_from_hint=False,
                        candidates=cand_list,
                        _retry_after_evict=_retry_after_evict,
                        quality=quality,
                        quark_download_api=quark_download_api,
                        quark_allow_raw_fallback=quark_allow_raw_fallback,
                        session_bind=session_bind,
                        meta_already_checked=True,
                    )
        except Exception as exc:
            if type(exc).__name__ == "QuarkStreamingUnavailableError":
                raise Dl2QuarkStreamingUnavailableError(str(exc)) from exc
            if _should_evict_adapter_on_error(exc):
                from app.services.dl2_redirect_parts.pool_cache import evict_account_adapter_everywhere

                evict_account_adapter_everywhere(
                    account_id,
                    drive_type=str(getattr(account, "drive_type", "") or ""),
                    account_name=str(getattr(account, "name", "") or ""),
                )
            logger.debug("dl2/%s 缓存/锚点 fid=%s 直取失败，降级查找: %s", drive_key, cached_fid, _format_exc(exc))
            if fid_from_hint:
                # v2.47.0 / B-02: URL 锚点 ?fid= 失效（如文件被移走或重建）时回查 DB 缓存最新 fid 兜底一次
                db_fid, db_is_dir, db_size, db_pc = _lookup_meta_with_optional_db(
                    db, account_id, cand_list, session_bind=session_bind
                )
                if db_is_dir:
                    raise Dl2PathNotFoundError("目标路径为目录，非可播放文件") from exc
                if db_fid and (db_fid != cached_fid or (db_pc and db_pc != cached_pick_code)):
                    return _resolve_drive_link(
                        db,
                        account,
                        drive_key,
                        clean_path,
                        user_agent=user_agent,
                        cached_fid=db_fid,
                        cached_size=db_size or cached_size,
                        cached_pick_code=db_pc,
                        fid_from_hint=False,
                        candidates=cand_list,
                        _retry_after_evict=_retry_after_evict,
                        quality=quality,
                        quark_download_api=quark_download_api,
                        quark_allow_raw_fallback=quark_allow_raw_fallback,
                        session_bind=session_bind,
                        meta_already_checked=True,
                    )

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
                from app.services.dl2_redirect_parts.pool_cache import evict_account_adapter_everywhere

                evict_account_adapter_everywhere(
                    account_id,
                    drive_type=str(getattr(account, "drive_type", "") or ""),
                    account_name=str(getattr(account, "name", "") or ""),
                )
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
            # P2-2 (M-18): 优先选用携带 cache_base_path 前缀的候选路径推导父目录，防缺前缀刷错目录
            primary_cand = str(cand_list[0] or "").strip()
            try:
                from app.services.dl302_settings import extract_dl302_cache_base_paths

                base_paths = [
                    "/" + str(bp or "").strip().strip("/")
                    for bp in extract_dl302_cache_base_paths(account)
                    if str(bp or "").strip().strip("/")
                ]
                for cand in cand_list:
                    c_norm = "/" + str(cand or "").strip().lstrip("/")
                    if any(c_norm == bp or c_norm.startswith(bp + "/") for bp in base_paths):
                        primary_cand = c_norm
                        break
            except Exception as bp_exc:
                logger.debug("dl2 self_heal resolve cache_base_paths skipped: %s", bp_exc)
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

                # M-10: report_cache_miss_and_heal 不依赖 DB 会话，先在无 DB 会话状态下执行云端急诊快刷，
                # 完成后再开毫秒级短会话回查更新后的 lsdir_cache，严禁持 DB 连接跨云端网络 I/O。
                hr = report_cache_miss_and_heal(
                    None,
                    account,
                    parent_dir,
                    refresh_fn=_heal_parent_once,
                )
                healed_ok = bool(hr.get("healed"))
                new_fid: str | None = None
                new_is_dir = False
                new_size = 0
                new_pc = ""
                if healed_ok:
                    if db is not None:
                        db.rollback()
                        db.expire_all()
                        new_fid, new_is_dir, new_size, new_pc = _lookup_cached_meta_full(db, account_id, cand_list)
                    else:
                        from app.db.session import session_scope

                        with session_scope(bind=session_bind, auto_commit=False) as short_db:
                            new_fid, new_is_dir, new_size, new_pc = _lookup_cached_meta_full(short_db, account_id, cand_list)
                if healed_ok and new_fid and not new_is_dir and (new_fid != cached_fid or (new_pc and new_pc != cached_pick_code)):
                    return _resolve_drive_link(
                        db,
                        account,
                        drive_key,
                        clean_path,
                        user_agent=user_agent,
                        cached_fid=new_fid,
                        cached_size=new_size or cached_size,
                        cached_pick_code=new_pc,
                        candidates=cand_list,
                        _retry_after_evict=False,
                        quality=quality,
                        quark_download_api=quark_download_api,
                        quark_allow_raw_fallback=quark_allow_raw_fallback,
                        session_bind=session_bind,
                        meta_already_checked=True,
                    )
            except Exception as heal_exc:
                logger.debug("dl2/%s 缓存自愈跳过 path=%s err=%s", drive_key, clean_path, heal_exc)
        raise Dl2PathNotFoundError(not_found_errors[-1])
    raise Dl2PathNotFoundError(f"网盘中未找到路径：/{clean_path}")


def _resolve_189_link(
    db: Session | None,
    account: DriveAccount,
    clean_path: str,
    *,
    user_agent: str = "",
    cached_fid: str | None = None,
    cached_size: int = 0,
    fid_from_hint: bool = False,
    candidates: list[str] | None = None,
    _retry_after_evict: bool = True,
    session_bind: Any = None,
    meta_already_checked: bool = False,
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
        fid_from_hint=fid_from_hint,
        candidates=candidates,
        _retry_after_evict=_retry_after_evict,
        session_bind=session_bind,
        meta_already_checked=meta_already_checked,
    )


def resolve_direct_link(
    db: Session,
    drive: str,
    path: str,
    *,
    user_agent: str = "",
    account_id: int | None = None,
    already_decoded: bool = False,
) -> DirectLink:
    """解析 `/dl2/{drive}/{path}` 直链（支持 189 / 115 / 139 / 123 / aliyun；可选精确指定 account_id 避免串账号）。"""
    drive_key = str(drive or "").strip().lower()
    if drive_key in DL2_NON_REDIRECTABLE:
        raise Dl2DriveNotRedirectableError(drive_key)
    if drive_key not in DL2_SUPPORTED:
        raise Dl2DriveUnsupportedError(drive_key or "unknown")
    clean_path = normalize_dl2_path(path, decode=not already_decoded)
    target_drive_type = DL2_SUPPORTED[drive_key]
    account = None
    if account_id is not None and int(account_id) > 0:
        cand = db.get(DriveAccount, int(account_id))
        if cand is not None and str(cand.drive_type or "").strip().lower() == target_drive_type.lower():
            account = cand
    if account is None:
        account = _select_account(db, target_drive_type)
    if account is None:
        raise Dl2NoAccountError(drive_key)
    if drive_key == "189":
        return _resolve_189_link(db, account, clean_path, user_agent=user_agent)
    return _resolve_drive_link(db, account, drive_key, clean_path, user_agent=user_agent)


def _normalize_allowed_drive_keys(allowed_drive_keys: Iterable[str] | None) -> set[str] | None:
    """M-02: 归一化边缘节点/调用方允许的目标网盘白名单（忽略 auto/cas 元路由，空返回 None 表示不限）。"""
    if allowed_drive_keys is None:
        return None
    norm: set[str] = set()
    for raw in allowed_drive_keys:
        k = str(raw or "").strip().lower()
        if not k or k in {"auto", "cas"}:
            continue
        norm.add(DL2_DRIVE_TYPE_TO_KEY.get(k, k))
    return norm or None


def _resolve_cas_manifest_link(
    db: Session | None,
    drive_key: str,
    clean_path: str,
    *,
    user_agent: str = "",
    quality: str = "",
    quark_download_api: str = "",
    exclude_account_ids: Iterable[int] | None = None,
    allowed_drive_keys: set[str] | None = None,
    session_bind: Any = None,
) -> DirectLink:
    """v2.32.0 / M-10: 解析 `.cas` 多源聚合清单并按「真 302 优先 → 请求驱动优先 → 故障自动切换」返回直链（短会话解耦网络 I/O）。"""
    from app.db.session import session_scope as _cas_session_scope
    from app.services import native_cas
    from app.services.dl2_redirect_parts.pool_cache import build_account_play_meta
    from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config

    def _cas_short_db(fn: Any) -> Any:
        if db is not None:
            return fn(db)
        with _cas_session_scope(bind=session_bind, auto_commit=False) as sdb:
            return fn(sdb)

    cas_root_dir = ""
    try:
        cas_root_dir = _cas_short_db(
            lambda sdb: str(load_dl302_config(get_or_create_dl302_setting(sdb)).get("cas_root_dir") or "").strip()
        )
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
        cloud_res = _cas_short_db(
            lambda sdb: native_cas.resolve_or_convert_legacy_cas_from_cloud(
                sdb,
                lookup_path,
                cas_root_dir=cas_root_dir,
                preferred_drive=preferred_drive,
                allow_rapid_materialize=True,
            )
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

    excluded_set = {int(x) for x in (exclude_account_ids or ()) if x is not None and int(x) > 0}
    ordered = sorted(sources, key=_source_rank)
    last_err: Exception | None = None
    blocked_by_allowlist = False
    manifest_size = int(manifest.get("size") or 0)

    def _load_cas_source_metas_for(
        sdb: Session,
        source_list: list[dict[str, Any]],
        target_manifest: dict[str, Any],
        *,
        track_allowlist: bool = True,
    ) -> list[tuple[str, Any, str, str | None, dict[str, Any]]]:
        nonlocal blocked_by_allowlist
        prepared: list[tuple[str, Any, str, str | None, dict[str, Any]]] = []
        for src in source_list:
            dkey = str(src.get("drive") or "").strip().lower()
            dkey = DL2_DRIVE_TYPE_TO_KEY.get(dkey, dkey)
            if dkey not in DL2_DRIVE_SPECS:
                continue
            if allowed_drive_keys is not None and dkey not in allowed_drive_keys:
                if track_allowlist:
                    blocked_by_allowlist = True
                continue
            acc_id = int(src.get("account_id") or 0)
            if acc_id > 0:
                if acc_id in excluded_set:
                    continue
                acc_orm = sdb.get(DriveAccount, acc_id)
            else:
                cand_accs = [a for a in _select_accounts(sdb, DL2_DRIVE_SPECS[dkey].drive_type) if int(a.id) not in excluded_set]
                acc_orm = cand_accs[0] if cand_accs else None
            if acc_orm is None or not bool(getattr(acc_orm, "enabled", False)) or int(acc_orm.id) in excluded_set:
                continue
            src_path = str(src.get("path") or target_manifest.get("rel_path") or "").strip().lstrip("/")
            src_fid = str(src.get("fid") or "").strip() or None
            if not src_path and not src_fid:
                continue
            prepared.append((dkey, build_account_play_meta(acc_orm) if db is None else acc_orm, src_path, src_fid, src))
        return prepared

    failed_not_found_sources: list[dict[str, Any]] = []
    for dkey, acc, src_path, src_fid, src in _cas_short_db(
        lambda sdb: _load_cas_source_metas_for(sdb, ordered, manifest, track_allowlist=True)
    ):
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
                session_bind=session_bind,
            )
        except Dl2PathNotFoundError as exc:
            last_err = exc
            failed_not_found_sources.append(src)
            logger.warning("dl2 cas source not found drive=%s acc=%s err=%s", dkey, acc.id, _format_exc(exc))
            continue
        except Exception as exc:
            last_err = exc
            logger.warning("dl2 cas source failover drive=%s acc=%s err=%s", dkey, acc.id, _format_exc(exc))
            continue

    # 仅当所有可尝试 source 均失败且存在 Dl2PathNotFoundError 时，利用清单内 hashes 按需重新秒传自愈（绝不在 401/403/429/超时等非缺失错误时误触发）
    # 注意：网络秒传 I/O 不包在 _cas_short_db 内，避免长时间占用 DB 连接池；内部按需使用短会话快照账号
    if failed_not_found_sources:
        remat_res = native_cas.rematerialize_cas_manifest_sources(
            db,
            lookup_path,
            manifest,
            cas_root_dir=cas_root_dir,
            preferred_drive=preferred_drive,
            allowed_drive_keys=allowed_drive_keys,
            exclude_account_ids=excluded_set,
            failed_sources=failed_not_found_sources,
            session_bind=session_bind,
        )
        if isinstance(remat_res, dict) and remat_res.get("ok"):
            healed_manifest = remat_res.get("manifest") if isinstance(remat_res.get("manifest"), dict) else manifest
            healed_sources = [s for s in (remat_res.get("new_sources") or []) if isinstance(s, dict)]
            if not healed_sources:
                healed_sources = [s for s in (healed_manifest.get("sources") or []) if isinstance(s, dict)]
            healed_ordered = sorted(healed_sources, key=_source_rank)
            healed_size = int(healed_manifest.get("size") or manifest_size or 0)
            for dkey, acc, src_path, src_fid, _src in _cas_short_db(
                lambda sdb: _load_cas_source_metas_for(sdb, healed_ordered, healed_manifest, track_allowlist=False)
            ):
                try:
                    return _resolve_drive_link(
                        db,
                        acc,
                        dkey,
                        src_path or str(healed_manifest.get("name") or "media"),
                        user_agent=user_agent,
                        cached_fid=src_fid,
                        cached_size=healed_size,
                        candidates=[f"/{src_path}"] if src_path else [],
                        quality=quality if dkey == "quark" else "",
                        quark_download_api=quark_download_api if dkey == "quark" else "",
                        session_bind=session_bind,
                    )
                except Exception as exc:
                    last_err = exc
                    logger.warning(
                        "dl2 cas rematerialized source resolve failed drive=%s acc=%s err=%s",
                        dkey,
                        acc.id,
                        _format_exc(exc),
                    )
                    continue
        else:
            remat_reason = str((remat_res or {}).get("reason") or "").strip() if isinstance(remat_res, dict) else ""
            if isinstance(last_err, Dl2PathNotFoundError) and remat_reason:
                raise Dl2PathNotFoundError(f"{last_err.message}（CAS 自动重新秒传自愈未命中：{remat_reason}）")

    if isinstance(last_err, Dl2Error):
        raise last_err
    if blocked_by_allowlist and last_err is None:
        raise Dl2Error(
            "EDGE_DRIVE_FORBIDDEN",
            "安全拦截：CAS 清单内可用源均不在当前节点允许的网盘白名单内",
            http_status=403,
        )
    raise Dl2UpstreamError(f"CAS 多源播放均不可用：{last_err or '无启用源账号'}")


def _try_transparent_cas_failover(
    db: Session | None,
    drive_key: str,
    clean_path: str,
    *,
    user_agent: str = "",
    quality: str = "",
    quark_download_api: str = "",
    exclude_account_ids: set[int] | None = None,
    candidate_accounts: list[Any] | None = None,
    allowed_drive_keys: set[str] | None = None,
    session_bind: Any = None,
) -> DirectLink | None:
    """Batch 4 / M-10: 普通 `/dl2/{drive}/{path}` 主盘全账号失败时，静默查找本地 `.cas` 清单并透明跨盘切至备用源。

    短会话读取配置与账号快照后立即释放 DB 连接，网络取链阶段绝不持 DB 连接。
    """
    from app.db.session import session_scope as _cas_session_scope
    from app.services import native_cas
    from app.services.dl2_redirect_parts.pool_cache import build_account_play_meta
    from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config

    def _cas_short_db(fn: Any) -> Any:
        if db is not None:
            return fn(db)
        with _cas_session_scope(bind=session_bind, auto_commit=False) as sdb:
            return fn(sdb)

    try:
        cas_root_dir = _cas_short_db(
            lambda sdb: str(load_dl302_config(get_or_create_dl302_setting(sdb)).get("cas_root_dir") or "").strip()
        )
    except Exception as exc:
        logger.debug("dl2 transparent cas failover config unavailable: %s", exc)
        return None
    if not cas_root_dir:
        return None

    lookup_candidates: list[str] = [clean_path]
    for acc in candidate_accounts or []:
        for base in extract_dl302_cache_base_paths(acc):
            b_norm = str(base or "").strip().strip("/")
            if b_norm and clean_path.startswith(b_norm + "/"):
                stripped = clean_path[len(b_norm) + 1 :].strip("/")
                if stripped and stripped not in lookup_candidates:
                    lookup_candidates.append(stripped)

    manifest: dict[str, Any] | None = None
    for cand_rel in lookup_candidates:
        manifest = native_cas.read_local_cas_manifest(cand_rel, cas_root_dir=cas_root_dir)
        if manifest is not None:
            break
    if not isinstance(manifest, dict):
        return None

    sources = [s for s in (manifest.get("sources") or []) if isinstance(s, dict)]
    if not sources:
        return None

    excluded = {int(x) for x in (exclude_account_ids or set()) if x is not None and int(x) > 0}

    def _rank(src: dict[str, Any]) -> tuple[int, int]:
        dkey = str(src.get("drive") or "").strip().lower()
        spec = DL2_DRIVE_SPECS.get(dkey)
        mode_rank = 0 if (spec and spec.mode == "redirect") else 1
        cross_drive_rank = 0 if dkey != drive_key else 1
        return (mode_rank, cross_drive_rank)

    manifest_size = int(manifest.get("size") or 0)

    def _load_failover_metas(sdb: Session) -> list[tuple[str, Any, str, str | None]]:
        prepared: list[tuple[str, Any, str, str | None]] = []
        for src in sorted(sources, key=_rank):
            dkey = str(src.get("drive") or "").strip().lower()
            dkey = DL2_DRIVE_TYPE_TO_KEY.get(dkey, dkey)
            if dkey not in DL2_DRIVE_SPECS:
                continue
            if allowed_drive_keys is not None and dkey not in allowed_drive_keys:
                continue
            acc_id = int(src.get("account_id") or 0)
            if acc_id > 0:
                if acc_id in excluded:
                    continue
                acc_orm = sdb.get(DriveAccount, acc_id)
            else:
                cand_accs = [a for a in _select_accounts(sdb, DL2_DRIVE_SPECS[dkey].drive_type) if int(a.id) not in excluded]
                acc_orm = cand_accs[0] if cand_accs else None
            if acc_orm is None or not bool(getattr(acc_orm, "enabled", False)) or int(acc_orm.id) in excluded:
                continue
            src_path = str(src.get("path") or manifest.get("rel_path") or "").strip().lstrip("/")
            src_fid = str(src.get("fid") or "").strip() or None
            if not src_path and not src_fid:
                continue
            prepared.append((dkey, build_account_play_meta(acc_orm) if db is None else acc_orm, src_path, src_fid))
        return prepared

    for dkey, acc, src_path, src_fid in _cas_short_db(_load_failover_metas):
        try:
            fallback_link = _resolve_drive_link(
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
                session_bind=session_bind,
            )
            dl2_stats.record_failover()
            logger.info(
                "dl2 transparent cas failover succeeded primary_drive=%s fallback_drive=%s fallback_account_id=%s path=%s",
                drive_key,
                dkey,
                acc.id,
                clean_path[:120],
            )
            return fallback_link
        except Exception as cas_exc:
            logger.debug("dl2 transparent cas failover source skipped drive=%s acc=%s err=%s", dkey, acc.id, _format_exc(cas_exc))
            continue
    return None


def _resolve_auto_drive_key(
    db: Session,
    clean_path: str,
    *,
    exclude_account_ids: Iterable[int] | None = None,
    allowed_drive_keys: set[str] | None = None,
) -> str:
    """v2.33.0 / M-02: 兼容旧 `/dl/auto/<path>` 链接——按 lsdir 缓存自动匹配拥有该文件的启用账号（真 302 优先，严守白名单）。"""
    excluded_set = {int(x) for x in (exclude_account_ids or ()) if x is not None and int(x) > 0}
    accounts = [
        a
        for a in (
            db.execute(
                select(DriveAccount)
                .where(DriveAccount.enabled.is_(True))
                .order_by(DriveAccount.priority.asc(), DriveAccount.id.asc())
            )
            .scalars()
            .all()
        )
        if int(a.id) not in excluded_set
    ]
    matches: list[tuple[int, int, str]] = []
    for idx, acc in enumerate(accounts):
        dkey = DL2_DRIVE_TYPE_TO_KEY.get(str(acc.drive_type or "").strip())
        if not dkey:
            continue
        if allowed_drive_keys is not None and dkey not in allowed_drive_keys:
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
            if allowed_drive_keys is not None and dkey not in allowed_drive_keys:
                continue
            if dkey and DL2_DRIVE_SPECS[dkey].mode == mode_want:
                return dkey
    raise Dl2NoAccountError("auto")


def resolve_for_redirect(
    db: Session | None,
    drive: str,
    path: str,
    *,
    user_agent: str = "",
    client_ip: str = "",
    nocache: bool = False,
    is_head: bool = False,
    from_prewarm: bool = False,
    quality: str = "",
    already_decoded: bool = False,
    hint_fid: str | None = None,
    hint_pick_code: str = "",
    hint_account_id: int | None = None,
    hint_size: int = 0,
    hint_sig: str | None = None,
    hint_trusted: bool = False,
    strict_account_id: int | None = None,
    priority_override: int | None = None,
    exclude_account_ids: Iterable[int] | None = None,
    session_bind: Any = None,
    allowed_drive_keys: Iterable[str] | None = None,
) -> tuple[DirectLink, str, float, float]:
    """统一入口：查缓存（115 按 UA 分桶 + v2.54.0 零 DB 热缓存快路径 + 混合分片/多副本 Sticky-IP 分流），未命中走 single-flight 并发去重。

    返回 (DirectLink, cache_state["hit"|"miss"|"prewarm"], resolve_ms, hop_ms)。
    """
    from app.db.session import session_scope
    from app.services.dl2_redirect_parts.pool_cache import (
        AccountPlayMeta,
        build_account_play_meta,
        candidate_drive_paths_from_meta,
        dl2_account_snapshot,
        dl2_path_meta_cache,
        evict_account_adapter_everywhere,
        lookup_cached_meta_batch,
    )
    from app.services.dl2_redirect_parts.router import (
        get_account_dl2_limits,
        get_cached_dl2_playback_options_fast,
        get_cached_dl2_routing_policy_fast,
    )

    def _run_short_db(fn: Any) -> Any:
        if db is not None:
            return fn(db)
        with session_scope(bind=session_bind, auto_commit=False) as short_db:
            return fn(short_db)

    bind_obj = getattr(db, "bind", None) if db is not None else session_bind
    bind_key = str(getattr(bind_obj, "url", "") or id(bind_obj)) if bind_obj is not None else ""

    norm_allowed_drives = _normalize_allowed_drive_keys(allowed_drive_keys)
    excluded_set = {int(x) for x in (exclude_account_ids or ()) if x is not None and int(x) > 0}
    drive_key = str(drive or "").strip().lower()
    clean_path = normalize_dl2_path(path, decode=(not already_decoded))
    if drive_key == "auto":
        drive_key = _run_short_db(
            lambda sdb: _resolve_auto_drive_key(
                sdb,
                clean_path,
                exclude_account_ids=excluded_set,
                allowed_drive_keys=norm_allowed_drives,
            )
        )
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
        cas_opts = get_cached_dl2_playback_options_fast() or _run_short_db(get_dl2_playback_options)
        cas_quark_api = str(cas_opts.get("quark_download_api") or "auto").strip().lower()
        allow_key_part = (("allow", tuple(sorted(norm_allowed_drives))),) if norm_allowed_drives is not None else ()
        base_cas_cache_key: tuple[Any, ...] = (
            "cas",
            drive_key,
            clean_path,
            cas_ua_bucket,
            f"q:{cas_q or 'raw'}",
            f"api:{cas_quark_api}",
        ) + allow_key_part
        cas_cache_key: tuple[Any, ...] = (
            base_cas_cache_key + (("excl", tuple(sorted(excluded_set))),)
            if excluded_set
            else base_cas_cache_key
        )
        cas_ttl = min(get_dl2_cache_ttl(), 600)
        if not nocache:
            cached_link, cache_state = dl2_link_cache.get_with_state(cas_cache_key, consume_prewarm=(not is_head and not from_prewarm))
            if cached_link is not None:
                return cached_link, cache_state, 0.0, 0.0
        else:
            dl2_link_cache.pop(cas_cache_key)
            if excluded_set:
                dl2_link_cache.pop(base_cas_cache_key)
        try:
            def _do_cas_resolve() -> DirectLink:
                return _resolve_cas_manifest_link(
                    db,
                    drive_key,
                    clean_path,
                    user_agent=user_agent,
                    quality=cas_q,
                    quark_download_api=cas_quark_api,
                    exclude_account_ids=excluded_set,
                    allowed_drive_keys=norm_allowed_drives,
                    session_bind=session_bind,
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
    if norm_allowed_drives is not None and drive_key not in norm_allowed_drives:
        raise Dl2Error(
            "EDGE_DRIVE_FORBIDDEN",
            f"当前节点未获授权解析网盘「{drive_key}」",
            http_status=403,
        )

    allow_scope: tuple[str, ...] | None = (
        tuple(sorted(norm_allowed_drives)) if norm_allowed_drives is not None else None
    )
    neg_strict_aid = int(strict_account_id) if (strict_account_id is not None and int(strict_account_id) > 0) else 0
    neg_key: tuple[Any, ...] = (
        drive_key,
        clean_path,
        neg_strict_aid,
        tuple(sorted(excluded_set)),
        id(bind_obj),
        allow_scope,
    )
    if nocache:
        dl2_negative_cache.evict_account_path(neg_strict_aid, clean_path)
        dl2_path_meta_cache.evict_path(clean_path)
    elif not from_prewarm and not (hint_fid and (hint_trusted or hint_sig)):
        neg_hit = dl2_negative_cache.get(neg_key)
        if neg_hit is not None:
            neg_code, neg_msg, neg_status = neg_hit
            if neg_code == "DL2_PATH_NOT_FOUND":
                raise Dl2PathNotFoundError(neg_msg)
            if neg_code == "DL2_NO_ACCOUNT":
                raise Dl2NoAccountError(drive_key)
            raise Dl2Error(neg_code, neg_msg, http_status=neg_status)

    spec = DL2_DRIVE_SPECS[drive_key]
    target_drive_type = DL2_SUPPORTED[drive_key]

    # v2.54.0 / M-10 / P1-R8: 30s 账号快照与 3s 播放/选路策略独立懒加载，3s 策略过期绝不连带重建 30-50 账号 Fernet 解密快照
    raw_accounts: list[AccountPlayMeta] | None = dl2_account_snapshot.get(bind_key, target_drive_type)
    playback_opts = get_cached_dl2_playback_options_fast()
    cached_policy = get_cached_dl2_routing_policy_fast() if db is None else None
    route_strategy: str | None = None
    prefer_cached: bool = True

    need_accounts = raw_accounts is None
    need_opts = playback_opts is None
    need_policy = cached_policy is None
    if need_accounts or need_opts or need_policy:
        def _load_missing_meta(sdb: Session) -> tuple[list[AccountPlayMeta] | None, dict[str, Any] | None, tuple[str, bool] | None]:
            loaded_metas = [build_account_play_meta(a) for a in _select_accounts(sdb, target_drive_type)] if need_accounts else None
            loaded_opts = get_dl2_playback_options(sdb) if need_opts else None
            loaded_pol = get_dl2_routing_policy(sdb) if need_policy else None
            return loaded_metas, loaded_opts, loaded_pol

        loaded_metas, loaded_opts, loaded_pol = _run_short_db(_load_missing_meta)
        if need_accounts and loaded_metas is not None:
            raw_accounts = loaded_metas
            dl2_account_snapshot.put(bind_key, target_drive_type, raw_accounts)
        if need_opts and loaded_opts is not None:
            playback_opts = loaded_opts
        if need_policy and loaded_pol is not None:
            route_strategy, prefer_cached = loaded_pol
        elif cached_policy is not None:
            route_strategy, prefer_cached = cached_policy
    else:
        route_strategy, prefer_cached = cached_policy

    if not raw_accounts:
        if neg_strict_aid <= 0:
            cas_fb = _try_transparent_cas_failover(
                db,
                drive_key,
                clean_path,
                user_agent=user_agent,
                quality=quality,
                exclude_account_ids=excluded_set,
                allowed_drive_keys=norm_allowed_drives,
                session_bind=session_bind,
            )
            if cas_fb is not None:
                return cas_fb, "miss", cas_fb.resolve_ms, cas_fb.hop_ms
        no_acc_err = Dl2NoAccountError(drive_key)
        if not nocache and not from_prewarm:
            dl2_negative_cache.set(neg_key, code=no_acc_err.code, message=no_acc_err.message, http_status=no_acc_err.http_status)
        raise no_acc_err
    if nocache:
        for acc in raw_accounts:
            dl2_link_cache.evict_account_path(int(acc.id), clean_path)
    if excluded_set:
        raw_accounts = [a for a in raw_accounts if int(a.id) not in excluded_set]
        if not raw_accounts:
            if neg_strict_aid <= 0:
                cas_fb = _try_transparent_cas_failover(
                    db,
                    drive_key,
                    clean_path,
                    user_agent=user_agent,
                    quality=quality,
                    exclude_account_ids=excluded_set,
                    allowed_drive_keys=norm_allowed_drives,
                    session_bind=session_bind,
                )
                if cas_fb is not None:
                    return cas_fb, "miss", cas_fb.resolve_ms, cas_fb.hop_ms
            no_acc_err = Dl2NoAccountError(drive_key)
            if not nocache and not from_prewarm:
                dl2_negative_cache.set(neg_key, code=no_acc_err.code, message=no_acc_err.message, http_status=no_acc_err.http_status)
            raise no_acc_err

    expected_url_token = str(playback_opts.get("dl2_url_token") or "").strip()

    # v2.50.0 (B-01/B-02/M-03/M-04): 强制锚点必须通过 HMAC 验签（或内部可信调用显式 hint_trusted=True），
    # 杜绝未签名 ?fid= IDOR 越权任意文件与多账号串号；同时透传签名内的 account_id 与 file_size。
    verified_hint_fid: str | None = None
    verified_hint_pc: str = ""
    verified_hint_aid: int | None = None
    verified_hint_size: int = 0
    if hint_fid and drive_key not in {"baidu", "local"}:
        if hint_trusted:
            verified_hint_fid = sanitize_dl2_anchor_param(hint_fid)
            verified_hint_pc = sanitize_dl2_anchor_param(hint_pick_code) or "" if drive_key == "115" else ""
            verified_hint_aid = int(hint_account_id) if (hint_account_id and int(hint_account_id) > 0) else None
            verified_hint_size = max(0, int(hint_size or 0))
        elif hint_sig:
            v_fid, v_pc, v_aid, v_sz, v_ok = verify_dl2_anchor(
                drive_key=drive_key,
                clean_path=clean_path,
                fid=hint_fid,
                pick_code=hint_pick_code,
                account_id=hint_account_id,
                file_size=hint_size,
                sig=hint_sig,
                url_token=expected_url_token,
            )
            if v_ok:
                verified_hint_fid = v_fid
                verified_hint_pc = v_pc
                verified_hint_aid = v_aid
                verified_hint_size = v_sz

    # M-03: 精准锁定目标账号（strict_account_id 优先；签名锚点含 aid 且存在于启用账号池时按单/多副本策略决定）
    effective_strict_aid: int | None = None
    if strict_account_id is not None and int(strict_account_id) > 0:
        effective_strict_aid = int(strict_account_id)
    if effective_strict_aid is not None:
        filtered = [a for a in raw_accounts if int(a.id) == effective_strict_aid]
        if not filtered:
            raise Dl2NoAccountError(f"{drive_key}#account={effective_strict_aid}")
        raw_accounts = filtered

    use_anchor_fast_path = bool(verified_hint_fid and drive_key not in {"baidu", "local"})
    anchor_target_aid: int | None = effective_strict_aid or verified_hint_aid
    anchor_aid_present = bool(anchor_target_aid and any(int(a.id) == anchor_target_aid for a in raw_accounts))
    if verified_hint_aid is not None and not anchor_aid_present:
        use_anchor_fast_path = False

    # v2.54.0: 批量 IN (...) 查询 + 20s 进程内热缓存替代 50 次逐账号 N+1 SQL
    cached_batch = None if nocache else dl2_path_meta_cache.get(bind_key, target_drive_type, clean_path)
    missing_metas = [a for a in raw_accounts if cached_batch is None or int(a.id) not in cached_batch]
    # 若仅 1 个账号且命中签名锚点，彻底跳过 DB lsdir_cache 查表（0 SQL 秒开）
    skip_db_for_single_anchor = bool(
        use_anchor_fast_path
        and len(raw_accounts) == 1
        and (not anchor_aid_present or int(raw_accounts[0].id) == anchor_target_aid)
    )
    meta_by_account: dict[int, tuple[list[str], str | None, bool, int, str]] = dict(cached_batch or {})
    if missing_metas and not skip_db_for_single_anchor:
        fetched_batch = _run_short_db(lambda sdb: lookup_cached_meta_batch(sdb, missing_metas, clean_path))
        meta_by_account.update(fetched_batch)
        if not excluded_set and effective_strict_aid is None:
            dl2_path_meta_cache.put(bind_key, target_drive_type, clean_path, meta_by_account)

    cached_hit_ids: set[int] = set()
    file_size_hint = verified_hint_size if use_anchor_fast_path else 0
    for acc in raw_accounts:
        aid = int(acc.id)
        apply_anchor_to_acc = use_anchor_fast_path and (
            (anchor_aid_present and aid == anchor_target_aid)
            or (not anchor_aid_present and len(raw_accounts) == 1)
        )
        if apply_anchor_to_acc:
            cands = meta_by_account[aid][0] if aid in meta_by_account else candidate_drive_paths_from_meta(acc, clean_path)
            meta_by_account[aid] = (cands, verified_hint_fid, False, verified_hint_size, verified_hint_pc)
            cached_hit_ids.add(aid)
        else:
            entry_m = meta_by_account.get(aid)
            if entry_m is None:
                cands = candidate_drive_paths_from_meta(acc, clean_path)
                entry_m = (cands, None, False, 0, "")
                meta_by_account[aid] = entry_m
            _, c_fid, c_is_dir, c_size, _ = entry_m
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
    quark_download_api = str(playback_opts.get("quark_download_api") or "auto").strip().lower()
    quark_streaming_fallback = str(playback_opts.get("quark_streaming_fallback") or "fallback_raw").strip().lower()
    quark_allow_raw_fallback = quark_streaming_fallback != "strict"

    def _make_cache_key(aid: int, fid_val: str | None = None) -> tuple[Any, ...]:
        """v2.50.0 (B-02/M-04): 纳入 fid 防跨文件缓存投毒/洗版陈旧链，移除 size_val 消除预热与锚点播放失配。"""
        fid_slot = str(fid_val or "").strip()
        base = (
            (int(aid), clean_path, fid_slot, ua_bucket)
            if spec.ua_bound
            else (int(aid), clean_path, fid_slot)
        )
        if drive_key == "quark":
            return base + (f"api:{quark_download_api}", f"q:{eff_quality or 'raw'}", f"fb:{quark_streaming_fallback}")
        return base

    cache_ttl = min(get_dl2_cache_ttl(), spec.default_ttl)
    eff_client_ip = str(client_ip or "").strip()
    is_multi_replica_pool = len(cached_hit_ids) >= 2 and effective_strict_aid is None
    # M-12: 仅显式选择 sticky_ip 时才先按 IP 粘性选路再查缓存，尊重 weighted_rr / smart 策略语义
    use_sticky_before_cache = bool(route_strategy == "sticky_ip")

    def _record_served(acc_obj: Any) -> None:
        if is_head or from_prewarm:
            return
        max_q, d_lim = get_account_dl2_limits(acc_obj)
        dl2_account_router.record_redirect_served(
            int(acc_obj.id),
            str(getattr(acc_obj, "name", "") or ""),
            drive_key,
            weight=get_account_dl2_weight(acc_obj),
            max_qps=max_q,
            daily_limit=d_lim,
        )

    # v2.54.0: 多副本池 / sticky_ip 模式先按客户端 IP 一致性选路再查对应副本热缓存，
    # 彻底避免 30–50 人并发把 100% 流量钉死在 1 号账号吃满 20 分钟；同观众 Range/Seek 仍 100% 命中同一副本热缓存！
    if use_sticky_before_cache:
        accounts = dl2_account_router.order_candidates(
            drive_key,
            raw_accounts,
            strategy=route_strategy,
            prefer_cached=prefer_cached,
            cached_ids=cached_hit_ids,
            file_size_hint=file_size_hint,
            record_selection=(not from_prewarm),
            client_ip=eff_client_ip,
            sticky_key=clean_path,
        )
        if not nocache and accounts:
            top_acc = accounts[0]
            top_id = int(top_acc.id)
            _, top_fid, top_is_dir, _, _ = meta_by_account[top_id]
            if not top_is_dir:
                hit_link, hit_state = dl2_link_cache.get_with_state(
                    _make_cache_key(top_id, top_fid),
                    consume_prewarm=(not is_head and not from_prewarm),
                )
                if hit_link is not None:
                    _record_served(top_acc)
                    return hit_link, hit_state, 0.0, 0.0
    else:
        # 传统单号/主备或无 IP 调用：先查未冷却/未超日限额的候选热缓存
        if not nocache:
            probe_order = (
                [a for a in raw_accounts if int(a.id) in cached_hit_ids]
                + [a for a in raw_accounts if int(a.id) not in cached_hit_ids]
                if prefer_cached and cached_hit_ids
                else list(raw_accounts)
            )
            cooling_fallback: tuple[DirectLink, str, Any] | None = None
            for cand_acc in probe_order:
                cand_id = int(cand_acc.id)
                _, cand_fid, cand_is_dir, _, _ = meta_by_account[cand_id]
                if cand_is_dir:
                    continue
                cand_key = _make_cache_key(cand_id, cand_fid)
                hit_link, hit_state = dl2_link_cache.get_with_state(
                    cand_key,
                    consume_prewarm=(not is_head and not from_prewarm),
                )
                if hit_link is not None:
                    if not dl2_account_router.is_in_cooldown(cand_id):
                        _record_served(cand_acc)
                        return hit_link, hit_state, 0.0, 0.0
                    if cooling_fallback is None:
                        cooling_fallback = (hit_link, hit_state, cand_acc)
            # 仅当池内已无任何健康备选号时才复用冷却号旧热链
            has_healthy_other = any(not dl2_account_router.is_in_cooldown(int(a.id)) for a in probe_order)
            if cooling_fallback is not None and not has_healthy_other:
                _record_served(cooling_fallback[2])
                return cooling_fallback[0], cooling_fallback[1], 0.0, 0.0

        accounts = dl2_account_router.order_candidates(
            drive_key,
            raw_accounts,
            strategy=route_strategy,
            prefer_cached=prefer_cached,
            cached_ids=cached_hit_ids,
            file_size_hint=file_size_hint,
            record_selection=(not from_prewarm),
            client_ip=eff_client_ip,
            sticky_key=clean_path,
        )
        # v2.54.0: 签名 ?aid= 锚点在单副本且账号健康时置顶快开；若该号在冷却中或多副本池启用负载均衡，不强钉死该号
        if (
            anchor_aid_present
            and anchor_target_aid is not None
            and not is_multi_replica_pool
            and not dl2_account_router.is_in_cooldown(anchor_target_aid)
        ):
            accounts = [a for a in accounts if int(a.id) == anchor_target_aid] + [
                a for a in accounts if int(a.id) != anchor_target_aid
            ]

    account = accounts[0]
    account_id = int(account.id)
    candidates, cached_fid, is_dir, cached_size, cached_pick_code = meta_by_account[account_id]
    if is_dir:
        if all(bool(meta_by_account[int(a.id)][2]) for a in accounts):
            raise Dl2PathNotFoundError("目标路径为目录，非可播放文件")

    cache_key: tuple[Any, ...] = _make_cache_key(account_id, cached_fid)

    def _resolve_for_single_account(
        acc: Any,
        acc_cands: list[str],
        acc_fid: str | None,
        acc_size: int,
        acc_pick_code: str = "",
        acc_used_hint: bool = False,
    ) -> DirectLink:
        from app.extensions.runtime.drive_op import (
            PRIORITY_BACKGROUND,
            PRIORITY_PLAYBACK,
            drive_op_priority,
            get_current_drive_priority,
            playback_probe_shield,
        )

        with playback_probe_shield.guard_if_probe(drive_key=drive_key, user_agent=user_agent) as is_probe:
            if priority_override is not None:
                prio = int(priority_override)
            elif from_prewarm or is_probe:
                prio = PRIORITY_BACKGROUND
            else:
                outer_prio = get_current_drive_priority()
                prio = outer_prio if outer_prio >= PRIORITY_BACKGROUND else PRIORITY_PLAYBACK
            with drive_op_priority(prio):
                already_checked = bool(int(acc.id) in meta_by_account and not acc_used_hint)
                if drive_key == "189":
                    return _resolve_189_link(
                        db,
                        acc,
                        clean_path,
                        user_agent=user_agent,
                        cached_fid=acc_fid,
                        cached_size=int(acc_size or 0),
                        fid_from_hint=acc_used_hint,
                        candidates=acc_cands,
                        session_bind=session_bind,
                        meta_already_checked=already_checked,
                    )
                return _resolve_drive_link(
                    db,
                    acc,
                    drive_key,
                    clean_path,
                    user_agent=user_agent,
                    cached_fid=acc_fid,
                    cached_size=int(acc_size or 0),
                    cached_pick_code=acc_pick_code,
                    fid_from_hint=acc_used_hint,
                    candidates=acc_cands,
                    quality=eff_quality,
                    quark_download_api=quark_download_api,
                    quark_allow_raw_fallback=quark_allow_raw_fallback,
                    session_bind=session_bind,
                    meta_already_checked=already_checked,
                )

    def _do_resolve() -> DirectLink:
        if not nocache:
            rechecked, _ = dl2_link_cache.get_with_state(cache_key, consume_prewarm=False)
            if rechecked is not None:
                return rechecked
        primary_exc: Exception | None = None
        link: DirectLink | None = None
        resolved_account_id = account_id
        resolved_acc_obj: Any = account
        resolved_fid = str(cached_fid or "")
        primary_used_hint = bool(
            use_anchor_fast_path
            and ((anchor_aid_present and account_id == anchor_target_aid) or (not anchor_aid_present and len(raw_accounts) == 1))
        )
        try:
            if is_dir:
                raise Dl2PathNotFoundError("目标路径为目录，非可播放文件")
            link = _resolve_for_single_account(
                account,
                candidates,
                cached_fid,
                int(cached_size or 0),
                cached_pick_code,
                acc_used_hint=primary_used_hint,
            )
            if link and link.fid:
                resolved_fid = str(link.fid)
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
                evict_account_adapter_everywhere(
                    account_id,
                    drive_type=str(getattr(account, "drive_type", "") or ""),
                    account_name=str(getattr(account, "name", "") or ""),
                )
                record_dl2_auth_failure(account_id, str(getattr(account, "name", "") or ""), drive_key, str(exc))
            # v2.54.0 / M-12 故障转移有界保护：
            # - 若 cached_hit_ids 非空，同样过滤冷却账号并硬上限 [:3]（防 50 副本池死链连撞 50 号风暴）；
            # - 若 cached_hit_ids 为空，最多盲探 3 个未冷却备选号。
            if cached_hit_ids:
                healthy_cached = [
                    a
                    for a in accounts[1:]
                    if int(a.id) in cached_hit_ids and not dl2_account_router.is_in_cooldown(int(a.id))
                ]
                failover_candidates = (healthy_cached or [a for a in accounts[1:] if int(a.id) in cached_hit_ids])[:3]
            else:
                failover_candidates = [a for a in accounts[1:] if not dl2_account_router.is_in_cooldown(int(a.id))][:3]
            for backup_acc in failover_candidates:
                b_id = int(backup_acc.id)
                b_cands, b_fid, b_is_dir, b_size, b_pc = meta_by_account.get(b_id) or (
                    candidate_drive_paths_from_meta(backup_acc, clean_path),
                    None,
                    False,
                    0,
                    "",
                )
                if b_is_dir:
                    continue
                try:
                    link = _resolve_for_single_account(
                        backup_acc,
                        b_cands,
                        b_fid,
                        int(b_size or 0),
                        b_pc,
                        acc_used_hint=False,
                    )
                    resolved_account_id = b_id
                    resolved_acc_obj = backup_acc
                    resolved_fid = str((link.fid if link else "") or b_fid or "")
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
                        evict_account_adapter_everywhere(
                            b_id,
                            drive_type=str(getattr(backup_acc, "drive_type", "") or ""),
                            account_name=str(getattr(backup_acc, "name", "") or ""),
                        )
                        record_dl2_auth_failure(b_id, str(getattr(backup_acc, "name", "") or ""), drive_key, str(b_exc))
                    logger.debug("dl2 failover candidate skipped account_id=%s err=%s", b_id, b_exc)
            if link is None:
                if effective_strict_aid is None:
                    tried_ids = set(excluded_set) | {int(a.id) for a in accounts}
                    cas_fb = _try_transparent_cas_failover(
                        db,
                        drive_key,
                        clean_path,
                        user_agent=user_agent,
                        quality=eff_quality,
                        quark_download_api=quark_download_api,
                        exclude_account_ids=tried_ids,
                        candidate_accounts=accounts,
                        allowed_drive_keys=norm_allowed_drives,
                        session_bind=session_bind,
                    )
                    if cas_fb is not None:
                        link = cas_fb
                        resolved_account_id = int(cas_fb.account_id or resolved_account_id)
                        resolved_fid = str(cas_fb.fid or resolved_fid)
            if link is None:
                if not nocache and not from_prewarm and isinstance(primary_exc, (Dl2PathNotFoundError, Dl2NoAccountError)):
                    dl2_negative_cache.set(
                        neg_key,
                        code=primary_exc.code,
                        message=primary_exc.message,
                        http_status=primary_exc.http_status,
                    )
                raise primary_exc

        dl2_stats.record_resolve(resolve_ms=link.resolve_ms, hop_ms=link.hop_ms)
        eff_cache_ttl = float(cache_ttl)
        if link.expires_at > 0:
            eff_cache_ttl = min(eff_cache_ttl, max(5.0, link.expires_at - time.time()))
        actual_account_id = int(link.account_id or resolved_account_id)
        actual_fid = str(link.fid or resolved_fid or "").strip()
        actual_cache_key = _make_cache_key(actual_account_id, actual_fid)
        dl2_link_cache.set(actual_cache_key, link, ttl_seconds=eff_cache_ttl, from_prewarm=from_prewarm)
        if not cached_fid and actual_fid:
            dl2_link_cache.set(_make_cache_key(actual_account_id, ""), link, ttl_seconds=eff_cache_ttl, from_prewarm=from_prewarm)
        if from_prewarm:
            dl2_stats.record_prewarm_populated(1)
        _record_served(resolved_acc_obj)
        return link

    sf_base_key: tuple[Any, ...] = (
        cache_key + (("allow", allow_scope),) if allow_scope is not None else cache_key
    )
    if nocache:
        link, _shared = dl2_single_flight.do(("nocache",) + sf_base_key, _do_resolve)
        return link, "miss", link.resolve_ms, link.hop_ms

    link, shared = dl2_single_flight.do(sf_base_key, _do_resolve)
    if shared:
        # M-12: SingleFlight 跟随者按实际落点 link.account_id 记账，避免故障转移后误记到已失效主号
        served_acc = next((a for a in accounts if int(a.id) == int(link.account_id or 0)), None)
        if served_acc is not None:
            _record_served(served_acc)
        elif int(link.account_id or 0) <= 0:
            _record_served(account)
        return link, "hit", 0.0, 0.0
    return link, ("prewarm" if from_prewarm else "miss"), link.resolve_ms, link.hop_ms


_PREWARM_INFLIGHT_LOCK = threading.Lock()
_PREWARM_INFLIGHT = False


def resolve_for_redirect_in_fresh_session(
    bind: Any,
    drive_key: str,
    clean_path: str,
    *,
    user_agent: str = "",
    client_ip: str = "",
    nocache: bool = False,
    is_head: bool = False,
    quality: str = "",
    already_decoded: bool = False,
    hint_fid: str | None = None,
    hint_pick_code: str = "",
    hint_account_id: int | None = None,
    hint_size: int = 0,
    hint_sig: str | None = None,
    hint_trusted: bool = False,
    strict_account_id: int | None = None,
    priority_override: int | None = None,
    exclude_account_ids: Iterable[int] | None = None,
    allowed_drive_keys: Iterable[str] | None = None,
    from_prewarm: bool = False,
):
    """v2.54.0: 彻底解耦 DB 短会话——热缓存命中 0 DB 会话，冷解析仅在毫秒级元数据查表时借用连接，SingleFlight/上游 HTTP 全程零持 DB 连接。"""
    return resolve_for_redirect(
        None,
        drive_key,
        clean_path,
        user_agent=user_agent,
        client_ip=client_ip,
        nocache=nocache,
        is_head=is_head,
        quality=quality,
        already_decoded=already_decoded,
        hint_fid=hint_fid,
        hint_pick_code=hint_pick_code,
        hint_account_id=hint_account_id,
        hint_size=hint_size,
        hint_sig=hint_sig,
        hint_trusted=hint_trusted,
        strict_account_id=strict_account_id,
        priority_override=priority_override,
        exclude_account_ids=exclude_account_ids,
        session_bind=bind,
        allowed_drive_keys=allowed_drive_keys,
        from_prewarm=from_prewarm,
    )
