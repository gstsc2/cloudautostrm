from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

import logging
import json
import time

from app.core.errors import ApiError, bad_request, not_found
from app.core.net_safety import get_client_ip
from app.core.deps import (
    CurrentUser, get_current_user, get_current_user_scoped,
    require_permissions, require_permissions_scoped,
)
from app.core.permissions import DRIVE_ACCOUNT_READ, DRIVE_ACCOUNT_WRITE
from app.db.session import get_db, session_scope
from app.schemas.drive_account import (
    DriveAccountBatchActionIn, DriveAccountBatchImportIn, DriveAccountCreateIn,
    DriveAccountLsdirCacheRefreshIn, DriveAccountLsdirCacheRefreshOut,
    DriveAccountLsdirCacheStatusListOut, DriveAccountLsdirCacheStatusOut,
    DriveAccountOut, DriveAccountPreviewBrowseIn, DriveAccountPreviewBrowseOut,
    DriveAccountStatusIn, DriveAccountUpdateIn, DriveProtocolDiagnosticIn,
    DriveProtocolDiagnosticOut, DriveTypeOut,
)
from app.schemas.drive_account_auth import (
    DriveAccountCaptchaSubmitIn, DriveAccountQrcodeStartIn,
    DriveAccountSmsSendIn, DriveAccountSmsStartIn, DriveAccountSmsSubmitIn,
)
from app.schemas.drive_account_probe_scheduler import DriveAccountProbeSchedulerSettingOut, DriveAccountProbeSchedulerSettingUpdateIn
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.adapters.drive_auth import DriveAuthRequired
from app.extensions.adapters.aliyun_adapter import AliyunAdapter
from app.extensions.runtime.adapter_credential_store import credential_callback_generation
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.extensions.runtime.task_scheduler import task_scheduler_manager
from app.models.drive_account import DriveAccount
from app.services.drive_account_probe_scheduler import get_or_create_drive_account_probe_scheduler_setting, update_drive_account_probe_scheduler_setting
from app.services.drive_account_auth_sessions import create_auth_session, delete_auth_session, get_auth_session
from app.services import audit
from app.services.drive_account_writeback import AuthCompletion
from app.services.drive_accounts import (
    _write_drive_account_oplog, count_account_references, create_drive_account,
    delete_drive_account, get_drive_account, list_cloud189_families,
    list_drive_accounts, clear_drive_account_cooldown, drive_account_list_status,
    merge_runtime_account_config, normalize_api_datetime, preview_browse_drive_account_dirs,
    probe_drive_account, refresh_drive_account_profiles, resolve_drive_account_config,
    serialize_drive_account, sign_in_drive_account, set_default_drive_account,
    set_drive_account_enabled, supported_drive_types, update_drive_account,
)
from app.services.drive_account_lsdir_cache import (
    delete_drive_account_lsdir_cache_by_account,
    get_drive_account_lsdir_cache_subtree_stats,
    is_same_or_child_path,
)
from app.services import drive_account_lsdir_refresh_status as refresh_status
from app.services.drive_account_lsdir_scan import rebuild_drive_account_lsdir_cache_for_current_302_path
from app.services.drive_protocol_diagnostic import capture_drive_protocol_diagnostic_snapshot
from app.services.drive_account_lsdir_static_state import clear_lsdir_scan_state, clear_static_scan_state
from app.services.dl302_settings import (
    extract_dl302_cache_base_path,
    extract_dl302_cache_base_paths,
    extract_dl302_static_cache_base_path,
)
from app.services.drive_account_signin_jobs import get_drive_account_signin_job, submit_drive_account_signin_job

router = APIRouter()

logger = logging.getLogger(__name__)


def _lsdir_refresh_status_payload(account_id: int | None) -> dict[str, object] | None:
    """账号列表自带刷新状态"""
    if account_id is None:
        return None
    return refresh_status.get_status(int(account_id))


_RELOAD_SKIP_LOGGED: dict[tuple[str, str], float] = {}


def _evict_drive_account_adapter_cache(
    account_id: int,
    *,
    drive_type: str | None = None,
    account_name: str | None = None,
    notify_playback: bool = False,
) -> None:
    """清理控制面本地 AdapterFactory 缓存；按需经 playback_sync 同步逐出播放进程适配器缓存（零直连 dl2_redirect）。"""
    dt = str(drive_type or "").strip()
    aname = str(account_name or "").strip()
    AdapterFactory.clear_cache(drive_type=dt or None, account_name=aname or None)
    if notify_playback:
        from app.services.playback_sync import notify_playback_sync

        notify_playback_sync(
            account_id=int(account_id),
            drive_type=dt or None,
            account_name=aname or None,
            invalidate_accounts=False,
        )


def _reload_dl302_if_needed(
    drive_type: str | None, *, enabled: bool = True, account: DriveAccount | None = None,
    account_id: int | None = None, account_name: str | None = None, old_account_name: str | None = None,
    account_deleted: bool = False, extra_evict_accounts: list[dict[str, Any]] | None = None,
) -> None:
    """R2-36 / v3.1.0: 账号/角色/策略变更 `<10ms` 推送 Go 数据面并精准驱逐关联主/子号缓存（不中断在播流）。"""
    import time as _t
    from app.services.dl302_settings import inspect_dl302_account_capability
    from app.services.drive_account_roles import build_role_invalidation_accounts
    from app.services.playback_sync import notify_playback_sync

    dt = str(drive_type or "").strip().lower()
    if dt == "115":
        try:
            from app.services.lsdir_engine.life_115_daemon import life_115_realtime_daemon
            life_115_realtime_daemon.notify_config_changed()
        except Exception as exc:
            logger.debug("唤醒 115 实时生活事件监听器跳过 err=%s", exc)
    evict_items = build_role_invalidation_accounts(
        account, account_id=account_id, drive_type=dt or None, account_name=account_name,
        old_account_name=old_account_name, account_deleted=account_deleted, extra_accounts=extra_evict_accounts,
    )
    notify_playback_sync(
        clear_dl2_cache=True, invalidate_accounts=True, account_deleted=bool(account_deleted),
        drive_type=dt or None, accounts=evict_items or None,
    )
    if not enabled:
        return
    if dt not in {"115", "cloud189", "cloud139", "quark", "uc", "guangya"}:
        return
    if account is not None:
        acc_id = int(getattr(account, "id", 0) or 0)
        cap = inspect_dl302_account_capability(account)
        if not bool(cap.get("supports_302", True)):
            err_cls = str(cap.get("unsupported_reason") or "missing_302_credential")
            key = (dt, f"acc:{acc_id}:{err_cls}")
            now = _t.monotonic()
            if now - _RELOAD_SKIP_LOGGED.get(key, 0.0) >= 3600.0:
                _RELOAD_SKIP_LOGGED[key] = now
                logger.info("dl302 reload/prewarm skipped for %s account=%s: %s (throttled 1h)", dt, getattr(account, "name", ""), err_cls)
            else:
                logger.debug("dl302 reload/prewarm skipped (throttled) for %s account=%s: %s", dt, getattr(account, "name", ""), err_cls)
            return
        if dt == "cloud189":
            cfg = resolve_drive_account_config(account)
            if not str(cfg.get("refresh_token") or cfg.get("refreshToken") or "").strip():
                key = (dt, f"acc:{acc_id}:missing_refresh_token")
                now = _t.monotonic()
                if now - _RELOAD_SKIP_LOGGED.get(key, 0.0) >= 3600.0:
                    _RELOAD_SKIP_LOGGED[key] = now
                    logger.info("dl302 reload/prewarm skipped for cloud189 account=%s: refresh_token missing (throttled 1h)", getattr(account, "name", ""))
                else:
                    logger.debug("dl302 reload/prewarm skipped (throttled) for cloud189 account=%s: refresh_token missing", getattr(account, "name", ""))
                return
    from app.services import core_client
    from app.services.playback_sync import is_control_with_split_playback

    if not is_control_with_split_playback() and core_client.is_local_core_available():
        try:
            core_client.reload_reverse_proxy()
        except Exception as exc:
            logger.debug("python reverse proxy reload skipped/failed: %s", exc)

def _out(
    item, *, db: Session | None = None, runtime_map=None,
    batch_cache_stats: dict[int, dict[str, Any]] | None = None,
) -> DriveAccountOut:
    from app.services.dl302_settings import extract_dl302_strm_scan_base_paths

    payload = serialize_drive_account(item, db=db, runtime_map=runtime_map)
    base_path = extract_dl302_cache_base_path(item)
    static_base_path = extract_dl302_static_cache_base_path(item)
    strm_paths = extract_dl302_strm_scan_base_paths(item)
    stats_base_path = base_path or static_base_path
    payload["has_302_path"] = bool(stats_base_path or strm_paths)
    payload["lsdir_cache_base_path"] = stats_base_path
    payload["lsdir_cache_static_base_path"] = static_base_path
    payload["strm_scan_base_path"] = ", ".join(strm_paths) if strm_paths else None
    payload["lsdir_cache_file_total"] = 0
    payload["lsdir_cache_updated_at"] = None
    payload["lsdir_cache_refresh"] = _lsdir_refresh_status_payload(getattr(item, "id", None))
    item_id = getattr(item, "id", None)
    if batch_cache_stats is not None and item_id is not None:
        st_b = batch_cache_stats.get(int(item_id))
        if st_b:
            payload["lsdir_cache_file_total"] = int(st_b.get("file_total") or 0)
            payload["lsdir_cache_updated_at"] = normalize_api_datetime(st_b.get("scanned_at"))
    elif db is not None and item_id is not None and stats_base_path:
        total = 0
        latest_scanned_at = None

        def _merge_stats(full_path: str | None) -> None:
            nonlocal total, latest_scanned_at
            if not full_path:
                return
            stats = get_drive_account_lsdir_cache_subtree_stats(db, account_id=int(item_id), full_path=full_path)
            total += int(stats.get("file_total") or 0)
            scanned_at = stats.get("scanned_at")
            if scanned_at and (latest_scanned_at is None or scanned_at > latest_scanned_at):
                latest_scanned_at = scanned_at

        _merge_stats(base_path)
        if static_base_path and not is_same_or_child_path(parent_path=base_path, child_path=static_base_path):
            _merge_stats(static_base_path)

        payload["lsdir_cache_file_total"] = total
        payload["lsdir_cache_updated_at"] = normalize_api_datetime(latest_scanned_at)
    if str(getattr(item, "drive_type", "") or "").strip().lower() == "115" and item_id is not None:
        from app.services.lsdir_engine.delta_115 import load_115_life_cursor

        life_st = load_115_life_cursor(int(item_id))
        if life_st:
            now_s = int(time.time())
            fb_until = int(life_st.get("web_fallback_until") or 0)
            in_fb = fb_until > now_s
            payload["life_cursor_ts"] = int(life_st.get("last_event_ts") or life_st.get("updated_at") or 0) or None
            payload["life_active_channel"] = "webapi" if in_fb else str(life_st.get("active_channel") or "proapi")
            payload["life_in_web_fallback"] = in_fb
    return DriveAccountOut(**payload)


def _drive_account_cache_signature(account: DriveAccount | None) -> dict[str, object] | None:
    if account is None:
        return None
    config = resolve_drive_account_config(account)
    dynamic_config = dict(config)
    from app.services.drive_account_roles import ACCOUNT_ROLE_CONFIG_KEYS
    for ignore_key in (
        "static_lsdir_cache_path", "default_transfer_dir", "default_library_root",
        "dl2_weight", "dl2_max_qps", "dl2_daily_redirect_limit", "account_group", "proxy_url",
        *ACCOUNT_ROLE_CONFIG_KEYS,
    ):
        dynamic_config.pop(ignore_key, None)
    base_paths = extract_dl302_cache_base_paths(account)
    return {
        "config": dynamic_config,
        "cookie": AdapterRegistry.serialize_config(account.drive_type, config),
        "base_path": base_paths[0] if base_paths else None,
        "base_paths": base_paths,
        "static_base_path": extract_dl302_static_cache_base_path(account),
        "drive_type": account.drive_type,
    }


def _should_rebuild_lsdir_cache(before: dict[str, object] | None, after: dict[str, object] | None) -> bool:
    if before is None or after is None:
        return True
    return (
        before.get("config") != after.get("config")
        or before.get("cookie") != after.get("cookie")
        or before.get("base_path") != after.get("base_path")
        or before.get("base_paths") != after.get("base_paths")
        or before.get("drive_type") != after.get("drive_type")
    )


def _should_rebuild_static_lsdir_cache(before: dict[str, object] | None, after: dict[str, object] | None) -> bool:
    if after is None:
        return False
    after_static = after.get("static_base_path")
    if before is None:
        return bool(after_static)
    return before.get("static_base_path") != after_static or before.get("drive_type") != after.get("drive_type")


def _request_lsdir_cache_rebuild(
    account_id: int,
    *,
    source: str,
    old_base_path: str | None = None,
    old_base_paths: list[str] | None = None,
    old_static_base_path: str | None = None,
    rebuild_dynamic: bool = True,
    rebuild_static: bool = False,
    rescan_static: bool = False,
) -> None:
    result = rebuild_drive_account_lsdir_cache_for_current_302_path(
        int(account_id),
        source=source,
        old_base_path=old_base_path,
        old_base_paths=old_base_paths,
        old_static_base_path=old_static_base_path,
        rebuild_dynamic=rebuild_dynamic,
        rebuild_static=rebuild_static,
        rescan_static=rescan_static,
    )
    logger.info(
        "drive account lsdir rebuild result account_id=%s source=%s cleared=%s queued=%s base_path=%s reason=%s static_requested=%s static_queued=%s static_skipped_reason=%s",
        account_id,
        source,
        result.get("cleared"),
        result.get("queued"),
        result.get("base_path"),
        result.get("reason"),
        result.get("static_requested"),
        result.get("static_queued"),
        result.get("static_skipped_reason"),
    )
    from app.services.drive_accounts import log_drive_cache_refresh_result

    log_drive_cache_refresh_result(int(account_id), result, source=source)


def _resolve_qrcode_auth_adapter(drive_type: str):
    normalized = str(drive_type or "").strip().lower()
    if normalized == "aliyun":
        return AliyunAdapter, "aliyun"
    adapter_class = AdapterFactory.ADAPTER_MAP.get(normalized)
    if adapter_class is None:
        return None, normalized
    if hasattr(adapter_class, "start_qrcode_auth") and hasattr(adapter_class, "poll_qrcode_auth"):
        return adapter_class, "standard"
    if hasattr(adapter_class, "start_tv_qrcode_auth") and hasattr(adapter_class, "poll_tv_qrcode_auth"):
        return adapter_class, "tv"
    return None, normalized


def _start_qrcode_adapter_session(
    *,
    initiator_user_id: int | None = None,
    drive_type: str,
    account_id: int,
    config: dict | None = None,
    client_type: str | None = None,
):
    adapter_class, adapter_mode = _resolve_qrcode_auth_adapter(drive_type)
    if adapter_class is None:
        raise bad_request("DRIVE_ACCOUNT_AUTH_UNSUPPORTED", "当前网盘暂不支持扫码认证")
    from app.services.drive_account_post_probe import call_qrcode_adapter_op

    cfg = dict(config or {})
    if adapter_mode == "aliyun":
        proxy_url = str(cfg.get("proxy_url") or "").strip()
        resp = call_qrcode_adapter_op(AliyunAdapter.generate_qrcode, proxy_url=proxy_url or None, prefix="生成二维码失败")
        if not isinstance(resp, dict) or not resp.get("success"):
            raise bad_request("DRIVE_ACCOUNT_AUTH_FAILED", "生成二维码失败", detail=str((resp or {}).get("message") or ""))
        data = resp.get("data") or {}
        qr_img = str(data.get("qrCodeImage") or data.get("qrCodeUrl") or "")
        session_adapter = {"t": data.get("t") or "", "ck": data.get("ck") or "", "proxy_url": proxy_url}
        session_payload = {
            "qrcode_url": qr_img,
            "qrcode_image": qr_img,
            "status": "NEW",
            "message": "请使用阿里云盘 App 扫描二维码",
        }
    elif adapter_mode == "standard":
        resp = call_qrcode_adapter_op(adapter_class.start_qrcode_auth, cfg, client_type=client_type, prefix="生成二维码失败")
        if not isinstance(resp, dict) or not resp.get("success"):
            raise bad_request("DRIVE_ACCOUNT_AUTH_FAILED", "生成二维码失败", detail=str((resp or {}).get("message") or ""))
        data = resp.get("data") or {}
        session_adapter = data.get("_session_meta") if isinstance(data.get("_session_meta"), dict) else {}
        qr_img = str(data.get("qrcode_image") or data.get("qrcode_url") or "")
        session_payload = {
            "qrcode_url": qr_img,
            "qrcode_image": qr_img,
            "status": str(data.get("status") or "NEW"),
            "message": str(data.get("message") or "等待扫码"),
        }
        if data.get("client_type"):
            session_payload["client_type"] = str(data.get("client_type"))
        if data.get("expires_in"):
            session_payload["expires_in"] = int(data["expires_in"])
        if data.get("expires_at"):
            session_payload["expires_at"] = int(data["expires_at"])
    else:
        resp = call_qrcode_adapter_op(adapter_class.start_tv_qrcode_auth, cfg, prefix="生成 TV 二维码失败")
        if not isinstance(resp, dict) or not resp.get("success"):
            raise bad_request("DRIVE_ACCOUNT_AUTH_FAILED", "生成 TV 二维码失败", detail=str((resp or {}).get("message") or ""))
        data = resp.get("data") or {}
        session_adapter = {"device_id": str(data.get("device_id") or cfg.get("device_id") or ""), "query_token": str(data.get("query_token") or cfg.get("query_token") or ""), "proxy_url": str(cfg.get("proxy_url") or "").strip()}
        session_payload = {
            "qrcode_url": data.get("qrcode_url") or "",
            "qrcode_image": data.get("qrcode_image") or data.get("qrcode_url") or "",
            "status": str(data.get("status") or "NEW"),
            "message": str(data.get("message") or "等待扫码"),
            "device_id": session_adapter["device_id"],
            "query_token": session_adapter["query_token"],
        }

    if not session_payload.get("expires_in"):
        session_payload["expires_in"] = 300
    if not session_payload.get("expires_at"):
        import time as _time
        session_payload["expires_at"] = int(_time.time()) + int(session_payload["expires_in"])

    return create_auth_session(
        account_id=account_id, initiator_user_id=initiator_user_id,
        drive_type=str(drive_type).strip().lower(),
        method="qrcode",
        adapter=session_adapter,
        payload=session_payload,
    )


_QRCODE_POLL_CACHE_TTL_SECONDS = 2.0


def _poll_qrcode_adapter_session(session, *, wait: int | None = None) -> tuple[bool, dict, str]:
    """轮询扫码会话；返回 (confirmed, config_patch, adapter_mode)。支持 wait=0 复用 2s 内缓存状态。"""
    adapter_class, adapter_mode = _resolve_qrcode_auth_adapter(session.drive_type)
    if adapter_class is None:
        raise bad_request("DRIVE_ACCOUNT_AUTH_UNSUPPORTED", "当前账号不支持扫码认证")
    poll_lock = getattr(session, "poll_lock", None)
    if poll_lock is not None:
        poll_lock.acquire()
    try:
        cur_status = str((session.payload or {}).get("status") or "").strip().upper()
        last_checked_at = float(getattr(session, "last_checked_at", 0.0) or 0.0)
        if (
            wait == 0
            and last_checked_at > 0.0
            and (time.time() - last_checked_at) < _QRCODE_POLL_CACHE_TTL_SECONDS
            and cur_status not in ("CONFIRMED", "EXPIRED", "CANCELED")
        ):
            return False, {}, adapter_mode

        from app.services.drive_account_post_probe import call_qrcode_adapter_op

        if adapter_mode == "aliyun":
            meta = session.adapter or {}
            resp = call_qrcode_adapter_op(
                AliyunAdapter.query_qrcode_status,
                str(meta.get("t") or ""),
                str(meta.get("ck") or ""),
                proxy_url=str(meta.get("proxy_url") or "").strip() or None,
                prefix="查询二维码状态失败",
            )
            if not isinstance(resp, dict) or not resp.get("success"):
                raise bad_request("DRIVE_ACCOUNT_AUTH_FAILED", "查询二维码状态失败", detail=str((resp or {}).get("message") or ""))
            data = resp.get("data") or {}
            session.payload.update({"status": str(data.get("status") or ""), "message": str(data.get("message") or "")})
            session.last_checked_at = time.time()
            if str(data.get("status") or "") == "CONFIRMED" and str(data.get("refresh_token") or ""):
                return True, {"refresh_token": str(data.get("refresh_token") or "")}, "aliyun"
            return False, {}, "aliyun"
        if adapter_mode == "standard":
            resp = call_qrcode_adapter_op(adapter_class.poll_qrcode_auth, session.adapter or {}, prefix="查询二维码状态失败")
            if not isinstance(resp, dict) or not resp.get("success"):
                raise bad_request("DRIVE_ACCOUNT_AUTH_FAILED", "查询二维码状态失败", detail=str((resp or {}).get("message") or ""))
            data = resp.get("data") or {}
            new_status = str(data.get("status") or session.payload.get("status") or "")
            session.payload.update(
                {
                    "status": new_status,
                    "message": str(data.get("message") or session.payload.get("message") or ""),
                }
            )
            if isinstance(session.adapter, dict) and new_status.strip().upper() == "SCANED":
                session.adapter["_last_status"] = "SCANED"
            if data.get("client_type"):
                session.payload["client_type"] = str(data.get("client_type"))
            session.last_checked_at = time.time()
            if str(data.get("status") or "") == "CONFIRMED":
                patch = data.get("config_patch") if isinstance(data.get("config_patch"), dict) else {}
                if not patch:
                    if data.get("cookie"):
                        patch["cookie"] = str(data["cookie"])
                    if data.get("ssoncookie"):
                        patch["ssoncookie"] = str(data["ssoncookie"])
                if patch:
                    return True, patch, "standard"
            return False, {}, "standard"

        resp = call_qrcode_adapter_op(adapter_class.poll_tv_qrcode_auth, session.adapter or {}, prefix="查询 TV 二维码状态失败")
        if not isinstance(resp, dict) or not resp.get("success"):
            from app.core.net_safety import humanize_adapter_error

            raise bad_request(
                "DRIVE_ACCOUNT_AUTH_FAILED",
                "查询 TV 二维码状态失败",
                detail=humanize_adapter_error(str((resp or {}).get("message") or "")),
            )
        data = resp.get("data") or {}
        from app.core.net_safety import humanize_adapter_error

        raw_msg = str(data.get("message") or session.payload.get("message") or "")
        clean_msg = humanize_adapter_error(raw_msg) if ("Client Error" in raw_msg or "http://" in raw_msg or "https://" in raw_msg) else raw_msg
        session.payload.update(
            {
                "status": str(data.get("status") or session.payload.get("status") or ""),
                "message": clean_msg,
                "device_id": str(data.get("device_id") or (session.adapter or {}).get("device_id") or ""),
                "query_token": str(data.get("query_token") or (session.adapter or {}).get("query_token") or ""),
            }
        )
        if data.get("qrcode_url") or data.get("qrcode_image"):
            session.payload["qrcode_url"] = str(data.get("qrcode_url") or data.get("qrcode_image") or "")
            session.payload["qrcode_image"] = str(data.get("qrcode_image") or data.get("qrcode_url") or "")
        session.adapter = {
            **dict(session.adapter or {}),
            "device_id": session.payload.get("device_id") or "",
            "query_token": session.payload.get("query_token") or "",
        }
        session.last_checked_at = time.time()
        if str(data.get("status") or "") == "CONFIRMED" and str(data.get("refresh_token") or ""):
            patch = {"refresh_token": str(data.get("refresh_token") or "")}
            if str(data.get("device_id") or "").strip():
                patch["device_id"] = str(data.get("device_id") or "").strip()
            if str(data.get("query_token") or "").strip():
                patch["query_token"] = str(data.get("query_token") or "").strip()
            return True, patch, "tv"
        return False, {}, "tv"
    finally:
        if poll_lock is not None:
            poll_lock.release()


@router.post('/auth/sms/start', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_precreate_auth_sms_start(
    request: Request,
    payload: DriveAccountSmsStartIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """v2.31.0: 无需预先建库，在「添加/编辑账号」抽屉内直接发起手机号短信验证码登录（天翼 189 / 移动 139 / 123 / 光鸭）。"""
    drive_type = str(payload.drive_type or "").strip().lower()
    if not drive_type:
        raise bad_request("DRIVE_TYPE_REQUIRED", "请先选择网盘类型")
    if drive_type not in _SMS_LOGIN_SUPPORTED_DRIVES:
        raise bad_request("DRIVE_ACCOUNT_AUTH_UNSUPPORTED", f"当前网盘（{drive_type}）暂不支持手机号短信验证码登录")
    cfg = dict(payload.config or {})
    phone_override = str(payload.phone or "").strip()
    if drive_type == "guangya" and phone_override:
        cfg["phone_number"] = phone_override
    cookie_str = AdapterRegistry.serialize_config(drive_type, cfg)
    adapter = AdapterFactory.create_adapter(
        drive_type,
        cookie=cookie_str,
        config=cfg,
        account_name=f"precreate-{drive_type}",
        no_login=True,
    )
    if adapter is None:
        raise bad_request("DRIVE_ACCOUNT_AUTH_FAILED", "网盘适配器初始化失败")
    from app.services.drive_account_post_probe import start_sms_auth_session_for_adapter

    session = start_sms_auth_session_for_adapter(
        adapter, initiator_user_id=current.user.id,
        account_id=0,
        drive_type=drive_type,
        phone_override=phone_override,
        already_valid_msg="该凭据已有效，无需短信重新登录",
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action='drive_account.auth_sms_precreate_start',
        target_type='drive_account',
        target_id=drive_type,
        ip=get_client_ip(request),
        user_agent=request.headers.get('user-agent'),
        success=True,
    )
    db.commit()
    return {
        "account_id": 0,
        "drive_type": session.drive_type,
        "method": session.method,
        "session_id": session.session_id,
        "payload": session.payload,
    }


@router.post('/auth/sms/{session_id}/submit', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_precreate_auth_sms_submit(
    request: Request,
    session_id: str,
    payload: DriveAccountSmsSubmitIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """v2.31.0: 提交预创建短信验证码并返回 config_patch，由前端自动填入表单（不直接写库）。"""
    session = get_auth_session(session_id, initiator_user_id=current.user.id)
    if session is None:
        raise ApiError(code="DRIVE_ACCOUNT_AUTH_SESSION_EXPIRED", message="短信会话已失效，请重新发起", http_status=410)
    if session.method != "sms":
        raise bad_request("DRIVE_ACCOUNT_AUTH_METHOD_MISMATCH", "认证方式不匹配")
    adapter = session.adapter
    from app.services.drive_account_post_probe import run_adapter_sms_submit

    run_adapter_sms_submit(adapter, payload.code)
    delete_auth_session(session_id, initiator_user_id=current.user.id)
    config_patch = dict(adapter.export_runtime_config() or {})
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action='drive_account.auth_sms_precreate_submit',
        target_type='drive_account',
        target_id=str(session.drive_type),
        ip=get_client_ip(request),
        user_agent=request.headers.get('user-agent'),
        success=True,
    )
    db.commit()
    return {
        "confirmed": True,
        "drive_type": session.drive_type,
        "session_id": session_id,
        "config_patch": config_patch,
        "message": "短信验证成功，凭据已自动填入表单",
    }


@router.post('/auth/qrcode/start', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_precreate_auth_qrcode_start(
    request: Request,
    payload: DriveAccountQrcodeStartIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """无需预先建库：在「添加/编辑账号」抽屉内直接发起扫码获取凭据。"""
    drive_type = str(payload.drive_type or "").strip().lower()
    if not drive_type:
        raise bad_request("DRIVE_TYPE_REQUIRED", "请先选择网盘类型")
    session = _start_qrcode_adapter_session(
        initiator_user_id=current.user.id,
        drive_type=drive_type,
        account_id=0,
        config=payload.config or {},
        client_type=payload.client_type,
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action='drive_account.auth_qrcode_precreate_start',
        target_type='drive_account',
        target_id=drive_type,
        ip=get_client_ip(request),
        user_agent=request.headers.get('user-agent'),
        success=True,
    )
    db.commit()
    return {
        "account_id": 0,
        "drive_type": session.drive_type,
        "method": "qrcode",
        "session_id": session.session_id,
        "payload": session.payload,
    }


@router.post('/auth/qrcode/{session_id}/poll', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_precreate_auth_qrcode_poll(
    request: Request,
    session_id: str,
    wait: int | None = Query(default=None, ge=0, le=10),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """轮询「添加/编辑账号」预扫码会话；未确认返回 200 {confirmed:false, status:"WAITING"}，确认返回 200 {confirmed:true}，失效/过期返回 410。"""
    session = get_auth_session(session_id, initiator_user_id=current.user.id)
    if session is None:
        raise ApiError(code="DRIVE_ACCOUNT_AUTH_SESSION_EXPIRED", message="认证会话已失效，请重新生成二维码", http_status=410)
    if session.method != "qrcode":
        raise bad_request("DRIVE_ACCOUNT_AUTH_METHOD_MISMATCH", "认证方式不匹配")

    confirmed, config_patch, _mode = _poll_qrcode_adapter_session(session, wait=wait)
    if confirmed:
        delete_auth_session(session_id, initiator_user_id=current.user.id)
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action='drive_account.auth_qrcode_precreate_confirm',
            target_type='drive_account',
            target_id=session.drive_type,
            ip=get_client_ip(request),
            user_agent=request.headers.get('user-agent'),
            success=True,
        )
        db.commit()
        return {
            "confirmed": True,
            "status": "CONFIRMED",
            "message": str(session.payload.get("message") or "扫码成功"),
            "drive_type": session.drive_type,
            "session_id": session_id,
            "payload": session.payload,
            "config_patch": config_patch,
        }

    cur_status = str(session.payload.get("status") or "WAITING").strip().upper() or "WAITING"
    if cur_status == "EXPIRED":
        delete_auth_session(session_id, initiator_user_id=current.user.id)
        _write_drive_account_oplog(
            db,
            action="auth_qrcode_poll",
            status="partial",
            account_id=session.account_id,
            drive_type=session.drive_type,
            stage="qrcode",
            error_message="二维码已过期",
            extra={"reason": "expired"},
        )
        db.commit()
        raise ApiError(
            code="DRIVE_ACCOUNT_AUTH_EXPIRED",
            message=str(session.payload.get("message") or "二维码已过期，请刷新二维码重试"),
            http_status=410,
        )
    if cur_status == "NEW":
        cur_status = "WAITING"
    return {
        "confirmed": False,
        "status": cur_status,
        "message": str(session.payload.get("message") or "等待扫码"),
        "drive_type": session.drive_type,
        "session_id": session_id,
        "payload": session.payload,
        "config_patch": {},
    }



@router.get('/auth/{session_id}', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_READ))])
def get_auth_session_status(session_id: str, current: CurrentUser = Depends(get_current_user)):
    session = get_auth_session(session_id, initiator_user_id=current.user.id)
    if session is None:
        raise not_found("DRIVE_ACCOUNT_AUTH_SESSION_NOT_FOUND", "认证会话已失效")
    return {"account_id": session.account_id, "drive_type": session.drive_type, "method": session.method, "session_id": session.session_id, "payload": session.payload}


def _accounts_out(db, accounts):
    stats, runtime = drive_account_list_status(db, accounts)
    return [_out(item, db=db, batch_cache_stats=stats, runtime_map=runtime) for item in accounts]


@router.get('', response_model=list[DriveAccountOut], dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_READ))])
def get_accounts(db: Session = Depends(get_db)):
    return _accounts_out(db, list_drive_accounts(db))


@router.get('/lsdir-cache/status', response_model=DriveAccountLsdirCacheStatusListOut, dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_READ))])
def get_accounts_lsdir_cache_status(db: Session = Depends(get_db)):
    """轻量级刷新状态轮询接口：不查缓存统计、不探测账号，只读刷新登记表。"""
    account_ids = [int(item.id) for item in list_drive_accounts(db)]
    return DriveAccountLsdirCacheStatusListOut(
        items=[DriveAccountLsdirCacheStatusOut(**status) for status in refresh_status.list_statuses(account_ids)]
    )


@router.get('/lsdir-cache/refresh/jobs/{job_id}', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_READ))])
def get_batch_lsdir_cache_refresh_job_status(job_id: str):
    """查询后台批量目录缓存刷新作业进度。"""
    from app.services.drive_account_lsdir_scan import get_batch_lsdir_cache_refresh_job

    return get_batch_lsdir_cache_refresh_job(job_id)


@router.post('/lsdir-cache/refresh', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_batch_lsdir_cache_refresh(
    request: Request,
    payload: dict[str, object] = Body(default_factory=dict),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """R2-130 & PB 级防超时：定向刷新指定路径。默认转后台异步作业立即返回 job_id，传 async=false 才同步执行。"""
    from app.services.drive_account_lsdir_scan import (
        execute_batch_lsdir_cache_refresh_plan,
        submit_batch_lsdir_cache_refresh_job,
    )

    raw_paths = payload.get("paths")
    paths = [str(p).strip() for p in raw_paths] if isinstance(raw_paths, list) else []
    paths = [p for p in paths if p]
    target_account_id = payload.get("account_id")
    rescan_static = bool(payload.get("rescan_static", False))
    force_empty_overwrite = bool(payload.get("force_empty_overwrite", False))
    async_mode = bool(payload.get("async", True))
    accounts = list_drive_accounts(db)
    if target_account_id is not None:
        accounts = [a for a in accounts if int(a.id) == int(target_account_id)]
    else:
        accounts = [a for a in accounts if bool(a.enabled)]

    plan: list[tuple[int, str, list[str]]] = []
    for acc in accounts:
        acc_roots = extract_dl302_cache_base_paths(acc)
        scan_paths = paths or acc_roots
        if not scan_paths:
            continue
        if paths and acc_roots:
            # 仅刷新与该账号根目录相交或子路径的目录（若都没配根目录则直接刷）
            matched_paths = [
                p for p in paths
                if any(
                    p == r or r == "/" or p.startswith(f"{r.rstrip('/')}/") or r.startswith(f"{p.rstrip('/')}/")
                    for r in acc_roots
                )
            ]
            if not matched_paths:
                continue
            scan_paths = matched_paths
        plan.append((int(acc.id), str(acc.name or ""), list(scan_paths)))

    db.commit()
    if async_mode:
        return submit_batch_lsdir_cache_refresh_job(
            plan,
            rescan_static=rescan_static,
            force_empty_overwrite=force_empty_overwrite,
        )
    # P1-3 (M-14): 同步模式在耗时网盘扫描前先归还 DB 连接，避免长时间占用连接池
    db.close()
    results = execute_batch_lsdir_cache_refresh_plan(
        plan,
        rescan_static=rescan_static,
        force_empty_overwrite=force_empty_overwrite,
    )
    return {"ok": True, "async": False, "refreshed": results, "total_accounts": len(results)}


def _probe_scheduler_out(item) -> DriveAccountProbeSchedulerSettingOut:
    return DriveAccountProbeSchedulerSettingOut(
        enabled=bool(getattr(item, "enabled", True)),
        crontab=str(getattr(item, "crontab", "0 4 * * *") or "0 4 * * *"),
        timezone=str(getattr(item, "timezone", "Asia/Shanghai") or "Asia/Shanghai"),
        enabled_only=bool(getattr(item, "enabled_only", True)),
        sign_in_enabled=bool(getattr(item, "sign_in_enabled", False)),
    )


@router.get('/types', response_model=list[DriveTypeOut], dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_READ))])
def get_drive_types():
    return [DriveTypeOut(**item) for item in supported_drive_types()]


@router.get('/scan-profiles', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_READ))])
def get_drive_scan_profiles():
    """v2.46.1: 返回各网盘专属默认扫盘策略 Profile（QPS / 并发度 / 分页与防风控说明）。"""
    from app.services.lsdir_engine.profiles import list_drive_scan_profiles

    return {"profiles": list_drive_scan_profiles()}


@router.post('/preview-browse', response_model=DriveAccountPreviewBrowseOut, dependencies=[Depends(require_permissions_scoped(DRIVE_ACCOUNT_WRITE))])
def post_preview_browse_drive_account_dirs(payload: DriveAccountPreviewBrowseIn):
    """新建/编辑账号保存前，直接用当前表单凭据实时浏览一级云盘目录（不落库、零长 DB 会话、经独立代理 SSRF 校验）。"""
    return preview_browse_drive_account_dirs(
        drive_type=payload.drive_type,
        config=payload.config,
        cookie=payload.cookie,
        account_id=payload.account_id,
        path=payload.path,
    )


@router.get('/probe/scheduler', response_model=DriveAccountProbeSchedulerSettingOut, dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_READ))])
def get_drive_account_probe_scheduler_setting(db: Session = Depends(get_db)):
    setting = get_or_create_drive_account_probe_scheduler_setting(db)
    db.commit()
    db.refresh(setting)
    return _probe_scheduler_out(setting)


@router.patch('/probe/scheduler', response_model=DriveAccountProbeSchedulerSettingOut, dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def patch_drive_account_probe_scheduler_setting(request: Request, payload: DriveAccountProbeSchedulerSettingUpdateIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    setting = update_drive_account_probe_scheduler_setting(db, **payload.model_dump(exclude_unset=True))
    audit.write_audit_log(db, actor_user_id=current.user.id, action='drive_account.probe_scheduler.update', target_type='drive_account_probe_scheduler_setting', target_id=str(setting.id), ip=get_client_ip(request), user_agent=request.headers.get('user-agent'), success=True)
    db.commit()
    db.refresh(setting)
    task_scheduler_manager.reload()
    return _probe_scheduler_out(setting)


@router.post('', response_model=DriveAccountOut, dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_account(request: Request, payload: DriveAccountCreateIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        account = create_drive_account(db, actor_user_id=current.user.id, **payload.model_dump())
    except Exception as exc:
        _write_drive_account_oplog(
            db,
            action="create",
            status="failed",
            account_name=payload.name,
            drive_type=payload.drive_type,
            stage="create",
            error_class=type(exc).__name__,
            error_message=getattr(exc, "message", None) or str(exc),
            config=payload.config if isinstance(payload.config, dict) else {},
        )
        db.commit()
        raise
    audit.audit_log(
        db, actor=current.user, action="drive_account.create", target_type="drive_account",
        target_id=account.id, target_name=account.name, ip=get_client_ip(request),
    )
    db.commit()
    db.refresh(account)
    try:
        _evict_drive_account_adapter_cache(
            int(account.id),
            drive_type=str(account.drive_type or ""),
            account_name=str(account.name or ""),
        )
    except Exception as exc:
        logger.debug("清理适配器缓存失败 account_id=%s err=%s", account.id, exc)
    _reload_dl302_if_needed(
        account.drive_type,
        enabled=bool(account.enabled),
        account=account,
    )
    if bool(account.enabled) and str(getattr(account, "runtime_status", "") or "") == "active":
        _request_lsdir_cache_rebuild(
            int(account.id),
            source="api.drive_accounts.create",
            rebuild_dynamic=True,
            rebuild_static=bool(extract_dl302_static_cache_base_path(account)),
        )
    return _out(account, db=db)


@router.post('/{account_id}/clear-cooldown', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_clear_cooldown(account_id: int, db: Session = Depends(get_db)):
    return clear_drive_account_cooldown(db, account_id)


@router.patch('/{account_id}', response_model=DriveAccountOut, dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def patch_account(request: Request, account_id: int, payload: DriveAccountUpdateIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    before_account = get_drive_account(db, account_id)
    # P1-4 (M-26) / v3.1.0 (M-2): 改名前先快照标量 old_name / old_drive_type / old_master_id，防解绑/换绑主号漏清旧主号热缓存
    old_account_name = str(before_account.name or "")
    old_drive_type = str(before_account.drive_type or "")
    from app.services.drive_account_roles import extract_account_role_fields as _extract_role_fields
    old_master_id = _extract_role_fields(resolve_drive_account_config(before_account)).get("master_account_id")
    before_signature = _drive_account_cache_signature(before_account)
    from app.services.drive_account_post_probe import dispatch_post_update_dirs_and_cache, extract_default_business_dirs
    before_default_dirs = set(extract_default_business_dirs(before_account))
    old_base_path = before_signature.get("base_path") if before_signature else None
    old_base_paths = before_signature.get("base_paths") if before_signature else None
    old_static_base_path = before_signature.get("static_base_path") if before_signature else None
    try:
        account = update_drive_account(db, account_id, actor_user_id=current.user.id, **payload.model_dump(exclude_unset=True))
    except Exception as exc:
        _write_drive_account_oplog(
            db,
            action="update",
            status="failed",
            account_id=account_id,
            account_name=before_account.name,
            drive_type=before_account.drive_type,
            stage="update",
            error_class=type(exc).__name__,
            error_message=getattr(exc, "message", None) or str(exc),
            config=payload.config if isinstance(payload.config, dict) else {},
        )
        db.commit()
        raise
    audit.audit_log(
        db, actor=current.user, action="drive_account.update", target_type="drive_account",
        target_id=account.id, target_name=account.name, ip=get_client_ip(request),
    )
    db.commit()
    db.refresh(account)
    try:
        _evict_drive_account_adapter_cache(
            int(account.id),
            drive_type=str(account.drive_type or ""),
            account_name=str(account.name or ""),
        )
    except Exception as exc:
        logger.debug("清理适配器缓存失败 account_id=%s err=%s", account.id, exc)
    _reload_dl302_if_needed(
        account.drive_type,
        enabled=bool(account.enabled),
        account=account,
        old_account_name=(old_account_name if old_account_name and old_account_name != str(account.name or "") else None),
        extra_evict_accounts=([{"account_id": int(old_master_id), "drive_type": old_drive_type or str(account.drive_type or ""), "evict_account_links": True}] if old_master_id else None),
    )
    if old_account_name and old_account_name != str(account.name or ""):
        try:
            AdapterFactory.clear_cache(drive_type=old_drive_type or str(account.drive_type or ""), account_name=old_account_name)
        except Exception as exc:
            logger.debug("清理旧名适配器缓存失败 account_id=%s err=%s", account.id, exc)
    after_signature = _drive_account_cache_signature(account)
    rebuild_dynamic = _should_rebuild_lsdir_cache(before_signature, after_signature)
    rebuild_static = _should_rebuild_static_lsdir_cache(before_signature, after_signature)
    dispatch_post_update_dirs_and_cache(
        account,
        before_default_dirs=before_default_dirs,
        need_cache_rebuild=bool(rebuild_dynamic or rebuild_static or (old_static_base_path and old_static_base_path != after_signature.get("static_base_path"))),
        rebuild_kwargs={"old_base_path": str(old_base_path or "") or None, "old_base_paths": list(old_base_paths) if isinstance(old_base_paths, list) else None, "old_static_base_path": str(old_static_base_path or "") or None, "rebuild_dynamic": rebuild_dynamic, "rebuild_static": rebuild_static},
        fallback_rebuild=_request_lsdir_cache_rebuild,
    )
    return _out(account, db=db)


@router.patch('/{account_id}/status', response_model=DriveAccountOut, dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def patch_account_status(request: Request, account_id: int, payload: DriveAccountStatusIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    if payload.enabled:
        account = probe_drive_account(db, account_id, initiator_user_id=current.user.id)
        if account.runtime_status != "active":
            set_drive_account_enabled(db, account_id, False)
            audit.write_audit_log(
                db,
                actor_user_id=current.user.id,
                action="drive_account.status",
                target_type="drive_account",
                target_name=account.name,
                target_id=str(account_id),
                ip=get_client_ip(request),
                user_agent=request.headers.get("user-agent"),
                success=False,
                detail=f"enabled=True probe=failed fail_count={getattr(account, 'probe_fail_count', 0) or 0} error={account.last_error or ''}",
            )
            db.commit()
            db.refresh(account)
            raise bad_request("DRIVE_ACCOUNT_PROBE_FAILED", "账号探测失败，无法启用", detail=account.last_error or "驱动初始化失败")
        set_drive_account_enabled(db, account_id, True)
        account.probe_fail_count = 0
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action="drive_account.status",
            target_type="drive_account",
            target_name=account.name,
            target_id=str(account_id),
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            success=True,
            detail="enabled=True probe=ok",
        )
        db.commit()
        db.refresh(account)
        try:
            _evict_drive_account_adapter_cache(
                int(account.id),
                drive_type=str(account.drive_type or ""),
                account_name=str(account.name or ""),
            )
        except Exception as exc:
            logger.debug("启用账号清理适配器缓存失败 account_id=%s err=%s", account.id, exc)
        _reload_dl302_if_needed(account.drive_type, enabled=True, account=account)
        return _out(account, db=db)

    account = set_drive_account_enabled(db, account_id, False)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="drive_account.status",
        target_type="drive_account",
        target_name=account.name,
        target_id=str(account_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail="enabled=False",
    )
    db.commit()
    db.refresh(account)
    try:
        _evict_drive_account_adapter_cache(
            int(account.id),
            drive_type=str(account.drive_type or ""),
            account_name=str(account.name or ""),
        )
    except Exception as exc:
        logger.debug("停用账号清理适配器缓存失败 account_id=%s err=%s", account.id, exc)
    _reload_dl302_if_needed(account.drive_type, enabled=True, account=account)
    return _out(account, db=db)


@router.post('/{account_id}/default', response_model=DriveAccountOut, dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_account_default(request: Request, account_id: int, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    account = set_default_drive_account(db, account_id)
    audit.write_audit_log(db, actor_user_id=current.user.id, action='drive_account.default', target_type='drive_account', target_id=str(account_id), ip=get_client_ip(request), user_agent=request.headers.get('user-agent'), success=True)
    db.commit()
    db.refresh(account)
    try:
        _evict_drive_account_adapter_cache(
            int(account.id),
            drive_type=str(account.drive_type or ""),
            account_name=str(account.name or ""),
        )
    except Exception as exc:
        logger.debug("清理适配器缓存失败 account_id=%s err=%s", account.id, exc)
    _reload_dl302_if_needed(
        account.drive_type,
        enabled=bool(account.enabled),
        account=account,
    )
    return _out(account, db=db)


@router.post('/{account_id}/lsdir-cache/refresh', response_model=DriveAccountLsdirCacheRefreshOut, dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_account_lsdir_cache_refresh(
    request: Request,
    account_id: int,
    payload: DriveAccountLsdirCacheRefreshIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    account = get_drive_account(db, account_id)
    base_path = extract_dl302_cache_base_path(account)
    static_base_path = extract_dl302_static_cache_base_path(account)
    if not base_path and not static_base_path:
        raise bad_request("DRIVE_ACCOUNT_302_PATH_REQUIRED", "当前账号未配置缓存路径")
    result = rebuild_drive_account_lsdir_cache_for_current_302_path(
        int(account_id),
        source="api.drive_accounts.lsdir_cache_refresh",
        rebuild_dynamic=True,
        rescan_static=bool(payload.rescan_static),
        force_empty_overwrite=bool(payload.force_empty_overwrite),
    )
    result["refresh_status"] = refresh_status.get_status(int(account_id))
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action='drive_account.lsdir_cache_refresh',
        target_type='drive_account',
        target_id=str(account_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get('user-agent'),
        success=True,
        detail=(
            f"queued={bool(result.get('queued'))} reason={result.get('reason') or ''} "
            f"base_path={base_path or static_base_path or ''} "
            f"static_requested={bool(result.get('static_requested'))} "
            f"static_queued={bool(result.get('static_queued'))} "
            f"static_skipped_reason={result.get('static_skipped_reason') or ''}"
        ),
    )
    db.commit()
    return DriveAccountLsdirCacheRefreshOut(**result)


@router.post(
    '/{account_id}/protocol-diagnostic',
    response_model=DriveProtocolDiagnosticOut,
    dependencies=[Depends(require_permissions_scoped(DRIVE_ACCOUNT_WRITE))],
)
def post_account_protocol_diagnostic(
    request: Request,
    account_id: int,
    payload: DriveProtocolDiagnosticIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user_scoped),
):
    """v2.58.0 (API-2): 导出白名单 Schema 骨架脱敏协议诊断快照（零长 DB 会话、60s 冷却、后台低优隔离）。"""
    req_body = payload or DriveProtocolDiagnosticIn()
    return capture_drive_protocol_diagnostic_snapshot(
        int(account_id),
        sample_path=req_body.sample_path,
        include_download_probe=bool(req_body.include_download_probe),
        actor_user_id=int(current.user.id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


@router.get('/{account_id}/references', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_READ))])
def get_account_references(account_id: int, db: Session = Depends(get_db)):
    """R2-49: 查询网盘账号在监控源/追剧任务/订阅中的引用计数。"""
    account = get_drive_account(db, account_id)
    refs = count_account_references(db, account.name, account_id=int(account.id))
    return {
        "account_id": int(account.id),
        "account_name": account.name,
        "total": sum(refs.values()),
        "references": refs,
    }


def _cleanup_deleted_accounts_runtime_state(deleted_accounts: list[tuple[int, str, str]]) -> None:
    """M-25: 统一单号与批量删号的本地扫描断点、适配器缓存、115 运行态与调度器清理。"""
    if not deleted_accounts:
        return
    has_115 = False
    for aid, dt, aname in deleted_accounts:
        clear_lsdir_scan_state(int(aid), str(dt or ""))
        clear_static_scan_state(int(aid), str(dt or ""))
        try:
            _evict_drive_account_adapter_cache(
                int(aid),
                drive_type=str(dt or ""),
                account_name=str(aname or ""),
            )
            if str(dt or "").strip().lower() == "115":
                has_115 = True
                from app.services.lsdir_engine.delta_115 import cleanup_115_account_runtime_state

                cleanup_115_account_runtime_state(int(aid))
        except Exception as exc:
            logger.debug("删除账号后清理适配器/115运行态跳过 account_id=%s err=%s", aid, exc)
    if has_115:
        try:
            from app.services.lsdir_engine.life_115_daemon import life_115_realtime_daemon

            life_115_realtime_daemon.notify_config_changed()
        except Exception as exc:
            logger.debug("删除 115 账号后唤醒生活事件守护跳过 err=%s", exc)
    try:
        from app.extensions.runtime.task_scheduler import task_scheduler_manager

        task_scheduler_manager.reload()
    except Exception as exc:
        logger.debug("删除账号后重载调度器跳过 err=%s", exc)


@router.delete('/{account_id}', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def delete_account(request: Request, account_id: int, force: bool = Query(False), demote_sub_players: bool = Query(False), current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    account = get_drive_account(db, account_id)
    was_enabled, drive_type, account_name = bool(account.enabled), getattr(account, "drive_type", None), str(getattr(account, "name", "") or "")
    res = delete_drive_account(db, account_id, actor_user_id=current.user.id, force=force, demote_sub_players=demote_sub_players)
    audit.audit_log(
        db, actor=current.user, action="drive_account.delete", target_type="drive_account",
        target_id=account.id, target_name=account_name, ip=get_client_ip(request),
    )
    db.commit()
    _cleanup_deleted_accounts_runtime_state([(int(account_id), str(drive_type or ""), account_name)])
    _reload_dl302_if_needed(drive_type, enabled=was_enabled, account_id=int(account_id), account_name=account_name, account_deleted=True, extra_evict_accounts=res.get("demoted_sub_players") or [])
    return {'ok': True, 'disabled': res.get("disabled") or {}, 'demoted_sub_players': res.get("demoted_sub_players") or []}


@router.post('/{account_id}/probe', response_model=DriveAccountOut, dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_account_probe(request: Request, account_id: int, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    before_acc = get_drive_account(db, account_id)
    was_active = str(getattr(before_acc, "runtime_status", "") or "") == "active"
    was_first_probe = getattr(before_acc, "last_checked_at", None) is None
    account = probe_drive_account(db, account_id, initiator_user_id=current.user.id)
    probe_ok = str(getattr(account, "runtime_status", "") or "") == "active"
    audit.write_audit_log(db, actor_user_id=current.user.id, action='drive_account.probe', target_type='drive_account', target_id=str(account_id), ip=get_client_ip(request), user_agent=request.headers.get('user-agent'), success=probe_ok, detail=None if probe_ok else (str(getattr(account, "last_error", "") or "")[:200] or None))
    db.commit()
    db.refresh(account)
    try:
        _evict_drive_account_adapter_cache(
            int(account.id),
            drive_type=str(account.drive_type or ""),
            account_name=str(account.name or ""),
        )
    except Exception as exc:
        logger.debug("清理适配器缓存失败 account_id=%s err=%s", account.id, exc)
    _reload_dl302_if_needed(
        account.drive_type,
        enabled=bool(account.enabled),
        account=account,
    )
    from app.services.drive_account_post_probe import schedule_post_probe_init_and_cache_rebuild

    schedule_post_probe_init_and_cache_rebuild(
        account,
        was_active=was_active,
        was_first_probe=was_first_probe,
        has_static_cache=bool(extract_dl302_static_cache_base_path(account)),
        source="api.drive_accounts.probe",
    )
    return _out(account, db=db)


@router.get('/{account_id}/cloud189/families', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_READ))])
def get_account_cloud189_families(account_id: int, db: Session = Depends(get_db)):
    """天翼云盘家庭云列表：展示 remark_name，保存 family_id。"""
    return {'items': list_cloud189_families(db, account_id)}


@router.post('/{account_id}/auth/start', response_model=DriveAccountOut, dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_account_auth_start(request: Request, account_id: int, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    account = probe_drive_account(db, account_id, initiator_user_id=current.user.id)
    audit.write_audit_log(db, actor_user_id=current.user.id, action='drive_account.auth_start', target_type='drive_account', target_id=str(account_id), ip=get_client_ip(request), user_agent=request.headers.get('user-agent'), success=True)
    db.commit()
    db.refresh(account)
    return _out(account, db=db)


@router.post('/{account_id}/auth/open-token/start', response_model=DriveAccountOut, dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_account_open_token_start(
    request: Request,
    account_id: int,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """R2-58: 天翼云盘在已扫码活跃（token_pending=true）时独立触发 302 open token 短信认证闭环，不破坏主 SSON 会话。"""
    account = get_drive_account(db, account_id)
    if str(account.drive_type or "").strip().lower() != "cloud189":
        raise bad_request("OPEN_TOKEN_UNSUPPORTED", "仅天翼云盘需要独立获取 302 开放平台令牌")
    auth = AuthCompletion(account)
    cfg = dict(auth.credentials_before_auth)
    cookie_str = AdapterRegistry.serialize_config(account.drive_type, cfg)
    adapter = AdapterFactory.create_adapter(
        "cloud189",
        cookie=cookie_str,
        config=cfg,
        account_name=account.name,
        no_login=True,
        generation=(account.id, auth.credential_epoch),
    )
    if adapter is None or not hasattr(adapter, "start_open_token_auth"):
        raise bad_request("OPEN_TOKEN_ADAPTER_UNAVAILABLE", "天翼云盘适配器不可用")
    try:
        with auth.callbacks():
            adapter.start_open_token_auth()
    except DriveAuthRequired as exc:
        new_session = create_auth_session(
            initiator_user_id=current.user.id,
            account_id=account.id,
            drive_type=account.drive_type,
            method=exc.method, adapter=exc.adapter or adapter, payload=exc.payload,
        )
        _write_drive_account_oplog(
            db,
            action="open_token_challenge",
            status="partial",
            account_id=account.id,
            account_name=account.name,
            drive_type=account.drive_type,
            stage="open_token",
            error_message=exc.message or "需要短信二次校验",
        )
        db.commit()
        raise ApiError(
            code="DRIVE_ACCOUNT_AUTH_REQUIRED",
            message=exc.message or "获取天翼 302 令牌需要短信二次校验",
            http_status=409,
            detail=json.dumps(
                {
                    "account_id": account.id,
                    "drive_type": account.drive_type,
                    "method": exc.method,
                    "session_id": new_session.session_id,
                    "payload": exc.payload,
                },
                ensure_ascii=False,
            ),
        )
    except Exception as exc:
        from app.core.net_safety import humanize_adapter_error

        msg = humanize_adapter_error(exc)
        _write_drive_account_oplog(
            db,
            action="open_token_obtain",
            status="failed",
            account_id=account.id,
            account_name=account.name,
            drive_type=account.drive_type,
            stage="open_token",
            error_message=msg,
        )
        db.commit()
        raise bad_request("OPEN_TOKEN_FAILED", msg)

    account = auth.lock(db)
    needs_probe = account.runtime_status == "reauth_required"
    config_snapshot = merge_runtime_account_config(account, adapter.export_runtime_config())
    update_drive_account(db, account.id, config=config_snapshot, credentials_before_auth=auth.credentials_before_auth)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="drive_account.open_token_obtain",
        target_type="drive_account",
        target_id=str(account.id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    _write_drive_account_oplog(
        db,
        action="open_token_obtain",
        status="success",
        account_id=account.id,
        account_name=account.name,
        drive_type=account.drive_type,
        stage="open_token",
    )
    db.commit()
    db.refresh(account)
    if needs_probe and account.runtime_status == "inactive":
        # The replacement clears the old error. Verify the new generation before marking it active.
        account = probe_drive_account(db, account_id, initiator_user_id=current.user.id)
    try:
        _evict_drive_account_adapter_cache(
            int(account.id),
            drive_type=str(account.drive_type or ""),
            account_name=str(account.name or ""),
        )
    except Exception as exc:
        logger.debug("清理适配器缓存失败 account_id=%s err=%s", account.id, exc)
    _reload_dl302_if_needed(
        account.drive_type,
        enabled=bool(account.enabled),
        account=account,
    )
    return _out(account, db=db)


@router.post('/{account_id}/auth/qrcode/start', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_account_auth_qrcode_start(
    request: Request,
    account_id: int,
    payload: DriveAccountQrcodeStartIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    account = db.get(DriveAccount, account_id)
    if account is None:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "网盘账号不存在")
    config = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
    session = _start_qrcode_adapter_session(
        initiator_user_id=current.user.id,
        drive_type=account.drive_type,
        account_id=account.id,
        config=config,
        client_type=(payload.client_type if payload else None),
    )
    audit.write_audit_log(db, actor_user_id=current.user.id, action='drive_account.auth_qrcode_start', target_type='drive_account', target_id=str(account_id), ip=get_client_ip(request), user_agent=request.headers.get('user-agent'), success=True)
    db.commit()
    return {"account_id": account.id, "drive_type": account.drive_type, "method": "qrcode", "session_id": session.session_id, "payload": session.payload}


@router.post('/auth/{session_id}/qrcode/poll', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_account_auth_qrcode_poll(
    request: Request,
    session_id: str,
    wait: int | None = Query(default=None, ge=0, le=10),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """轮询账号级扫码会话；与预建扫码统一口径：未确认返回 200 {confirmed:false, status:"WAITING"}，确认返回 200 {confirmed:true, account:...}，失效/过期返回 410。"""
    session = get_auth_session(session_id, initiator_user_id=current.user.id)
    if session is None:
        raise ApiError(code="DRIVE_ACCOUNT_AUTH_SESSION_EXPIRED", message="认证会话已失效，请重新生成二维码", http_status=410)
    if session.method != "qrcode":
        raise bad_request("DRIVE_ACCOUNT_AUTH_METHOD_MISMATCH", "认证方式不匹配")

    auth = AuthCompletion(get_drive_account(db, session.account_id))
    with auth.callbacks():
        confirmed, config_patch, adapter_mode = _poll_qrcode_adapter_session(session, wait=wait)
    if confirmed:
        delete_auth_session(session_id, initiator_user_id=current.user.id)
        account = auth.lock(db)
        was_active = str(getattr(account, "runtime_status", "") or "").strip().lower() == "active"
        was_first_probe = getattr(account, "last_checked_at", None) is None
        config = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
        config.update(config_patch)
        update_drive_account(db, account.id, config=config, credentials_before_auth=auth.credentials_before_auth)
        db.commit()
        if adapter_mode != "tv":
            account = probe_drive_account(db, account.id, initiator_user_id=current.user.id)
        else:
            db.refresh(account)
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action='drive_account.auth_qrcode_confirm',
            target_type='drive_account',
            target_id=str(account.id),
            ip=get_client_ip(request),
            user_agent=request.headers.get('user-agent'),
            success=True,
            detail="tv_credentials_saved" if adapter_mode == "tv" else f"qrcode_saved:{adapter_mode}",
        )
        db.commit()
        db.refresh(account)
        try:
            _evict_drive_account_adapter_cache(
                int(account.id),
                drive_type=str(account.drive_type or ""),
                account_name=str(account.name or ""),
            )
        except Exception as exc:
            logger.debug("扫码确认清理适配器缓存失败 account_id=%s err=%s", account.id, exc)
        _reload_dl302_if_needed(account.drive_type, enabled=bool(account.enabled), account=account)
        from app.services.drive_account_post_probe import trigger_post_auth_cache_refresh

        trigger_post_auth_cache_refresh(
            account,
            was_active=was_active,
            was_first_probe=was_first_probe,
            has_static_cache=bool(extract_dl302_static_cache_base_path(account)),
            source="api.drive_accounts.auth_qrcode_confirm_tv" if adapter_mode == "tv" else "api.drive_accounts.auth_qrcode_confirm",
            fallback_rebuild=_request_lsdir_cache_rebuild,
        )
        account_out = _out(account, db=db)
        return {
            **account_out.model_dump(mode="json"),
            "confirmed": True,
            "status": "CONFIRMED",
            "message": str(session.payload.get("message") or "扫码成功"),
            "account_id": account.id,
            "drive_type": account.drive_type,
            "session_id": session_id,
            "payload": session.payload,
            "account": account_out.model_dump(mode="json"),
        }

    cur_status = str(session.payload.get("status") or "WAITING").strip().upper() or "WAITING"
    if cur_status == "EXPIRED":
        delete_auth_session(session_id, initiator_user_id=current.user.id)
        _write_drive_account_oplog(
            db,
            action="auth_qrcode_poll",
            status="partial",
            account_id=session.account_id,
            drive_type=session.drive_type,
            stage="qrcode",
            error_message="二维码已过期",
            extra={"reason": "expired"},
        )
        db.commit()
        raise ApiError(
            code="DRIVE_ACCOUNT_AUTH_EXPIRED",
            message=str(session.payload.get("message") or "二维码已过期，请刷新二维码重试"),
            http_status=410,
        )
    if cur_status == "NEW":
        cur_status = "WAITING"
    audit.write_audit_log(db, actor_user_id=current.user.id, action='drive_account.auth_qrcode_poll', target_type='drive_account', target_id=str(session.account_id), ip=get_client_ip(request), user_agent=request.headers.get('user-agent'), success=True)
    db.commit()
    return {
        "confirmed": False,
        "status": cur_status,
        "message": str(session.payload.get("message") or "等待扫码"),
        "account_id": session.account_id,
        "drive_type": session.drive_type,
        "method": "qrcode",
        "session_id": session.session_id,
        "payload": session.payload,
    }


@router.post('/auth/{session_id}/captcha', response_model=DriveAccountOut | dict[str, Any], dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_account_auth_captcha_submit(request: Request, session_id: str, payload: DriveAccountCaptchaSubmitIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    session = get_auth_session(session_id, initiator_user_id=current.user.id)
    if session is None:
        raise not_found("DRIVE_ACCOUNT_AUTH_SESSION_NOT_FOUND", "认证会话已失效")
    if session.method != "captcha":
        raise bad_request("DRIVE_ACCOUNT_AUTH_METHOD_MISMATCH", "认证方式不匹配")
    adapter = session.adapter
    from app.services.drive_account_post_probe import run_adapter_captcha_submit

    auth = AuthCompletion(get_drive_account(db, session.account_id)) if int(session.account_id or 0) > 0 else None
    try:
        with auth.callbacks() if auth else credential_callback_generation(None):
            run_adapter_captcha_submit(adapter, payload.code)
    except DriveAuthRequired as exc:
        delete_auth_session(session_id, initiator_user_id=current.user.id)
        new_session = create_auth_session(
            initiator_user_id=current.user.id,
            account_id=session.account_id,
            drive_type=session.drive_type,
            method=exc.method, adapter=exc.adapter or adapter, payload=exc.payload,
        )
        raise ApiError(
            code="DRIVE_ACCOUNT_AUTH_REQUIRED",
            message=exc.message or "需要二次认证",
            http_status=409,
            detail=json.dumps(
                {
                    "account_id": session.account_id,
                    "drive_type": session.drive_type,
                    "method": exc.method,
                    "session_id": new_session.session_id,
                    "payload": exc.payload,
                },
                ensure_ascii=False,
            ),
        )
    delete_auth_session(session_id, initiator_user_id=current.user.id)
    if auth is None:
        # 预创建图形验证码（如新建天翼短信触发图形码）未落库前直接返回 config_patch，不查 DB 避免误报 404
        return {
            "confirmed": True,
            "drive_type": session.drive_type,
            "session_id": session_id,
            "config_patch": dict(adapter.export_runtime_config() or {}),
            "message": "图形验证码校验通过",
        }
    account = auth.lock(db)
    update_drive_account(db, session.account_id, config=merge_runtime_account_config(account, adapter.export_runtime_config()),
                         credentials_before_auth=auth.credentials_before_auth)
    db.commit()
    account = probe_drive_account(db, session.account_id, initiator_user_id=current.user.id)
    audit.write_audit_log(db, actor_user_id=current.user.id, action='drive_account.auth_captcha', target_type='drive_account', target_id=str(session.account_id), ip=get_client_ip(request), user_agent=request.headers.get('user-agent'), success=True)
    db.commit()
    db.refresh(account)
    try:
        _evict_drive_account_adapter_cache(
            int(account.id),
            drive_type=str(account.drive_type or ""),
            account_name=str(account.name or ""),
        )
    except Exception as exc:
        logger.debug("验证码确认清理适配器缓存失败 account_id=%s err=%s", account.id, exc)
    _reload_dl302_if_needed(
        account.drive_type,
        enabled=bool(account.enabled),
        account=account,
    )
    _request_lsdir_cache_rebuild(
        int(account.id),
        source="api.drive_accounts.auth_captcha",
        rebuild_dynamic=True,
        rebuild_static=False,
    )
    return _out(account, db=db)


_SMS_LOGIN_SUPPORTED_DRIVES = {"cloud189", "cloud139", "guangya"}


@router.post('/{account_id}/auth/sms/start', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_account_auth_sms_start(
    request: Request,
    account_id: int,
    payload: DriveAccountSmsStartIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """v2.30.0 / v2.37.13: 统一发起网盘「手机号 + 短信验证码」登录会话（支持天翼 189 / 移动 139 / 光鸭；123 云盘官方短信受滑块风控限制请用账密登录）。"""
    account = get_drive_account(db, account_id)
    drive_type = str(account.drive_type or "").strip().lower()
    if drive_type not in _SMS_LOGIN_SUPPORTED_DRIVES:
        raise bad_request(
            "DRIVE_ACCOUNT_AUTH_UNSUPPORTED",
            f"当前网盘（{account.drive_type}）暂不支持手机号短信验证码登录",
        )

    cfg = resolve_drive_account_config(account)
    phone_override = str((payload.phone if payload else "") or "").strip()
    if drive_type == "guangya" and phone_override:
        cfg["phone_number"] = phone_override
    cookie_str = AdapterRegistry.serialize_config(account.drive_type, cfg)
    adapter = AdapterFactory.create_adapter(
        account.drive_type,
        cookie=cookie_str,
        config=cfg,
        account_name=account.name,
        no_login=True,
    )
    if adapter is None:
        raise bad_request("DRIVE_ACCOUNT_AUTH_FAILED", "网盘适配器初始化失败")

    from app.services.drive_account_post_probe import start_sms_auth_session_for_adapter

    new_session = start_sms_auth_session_for_adapter(
        adapter, initiator_user_id=current.user.id,
        account_id=account.id,
        drive_type=account.drive_type,
        phone_override=phone_override,
        already_valid_msg="当前账号已在线，无需短信重新认证",
    )

    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action='drive_account.auth_sms_start',
        target_type='drive_account',
        target_id=str(account_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get('user-agent'),
        success=True,
    )
    db.commit()
    return {
        "account_id": account.id,
        "drive_type": account.drive_type,
        "method": new_session.method,
        "session_id": new_session.session_id,
        "payload": new_session.payload,
    }


@router.post('/auth/{session_id}/sms/send', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_account_auth_sms_send(
    request: Request,
    session_id: str,
    payload: DriveAccountSmsSendIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    session = get_auth_session(session_id, initiator_user_id=current.user.id)
    if session is None:
        raise ApiError(code="DRIVE_ACCOUNT_AUTH_SESSION_EXPIRED", message="短信会话已失效，请重新获取验证码", http_status=410)
    if session.method != "sms":
        raise bad_request("DRIVE_ACCOUNT_AUTH_METHOD_MISMATCH", "认证方式不匹配")
    adapter = session.adapter
    phone_arg = str((payload.phone if payload else "") or "").strip()
    captcha_arg = str((payload.captcha_code if payload else "") or "").strip()
    try:
        import inspect

        sig = inspect.signature(adapter.send_sms)
        call_kwargs: dict[str, Any] = {}
        if "phone" in sig.parameters and phone_arg:
            call_kwargs["phone"] = phone_arg
        if "captcha_code" in sig.parameters and captcha_arg:
            call_kwargs["captcha_code"] = captcha_arg
        result = adapter.send_sms(**call_kwargs)
    except DriveAuthRequired as exc:
        delete_auth_session(session_id, initiator_user_id=current.user.id)
        new_session = create_auth_session(
            initiator_user_id=current.user.id,
            account_id=session.account_id,
            drive_type=session.drive_type,
            method=exc.method, adapter=exc.adapter or adapter, payload=exc.payload,
        )
        raise ApiError(
            code="DRIVE_ACCOUNT_AUTH_REQUIRED",
            message=exc.message or "发送短信前需要图形验证码校验",
            http_status=409,
            detail=json.dumps(
                {
                    "account_id": session.account_id,
                    "drive_type": session.drive_type,
                    "method": exc.method,
                    "session_id": new_session.session_id,
                    "payload": exc.payload,
                },
                ensure_ascii=False,
            ),
        )
    except ApiError:
        raise
    except Exception as exc:
        from app.services.drive_account_post_probe import format_auth_exception_message

        msg = format_auth_exception_message(exc, prefix="短信发送失败")
        logger.warning("网盘短信发送失败 account_id=%s err=%s", session.account_id, msg)
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action='drive_account.auth_sms_send',
            target_type='drive_account',
            target_id=str(session.account_id),
            ip=get_client_ip(request),
            user_agent=request.headers.get('user-agent'),
            success=False,
        )
        db.commit()
        raise bad_request("DRIVE_ACCOUNT_AUTH_SMS_FAILED", msg)
    if isinstance(result, dict) and result.get("mobile"):
        session.payload = {**(session.payload or {}), "mobile": result["mobile"]}
    audit.write_audit_log(db, actor_user_id=current.user.id, action='drive_account.auth_sms_send', target_type='drive_account', target_id=str(session.account_id), ip=get_client_ip(request), user_agent=request.headers.get('user-agent'), success=True)
    db.commit()
    return result


@router.post('/auth/{session_id}/sms/submit', response_model=DriveAccountOut, dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_account_auth_sms_submit(request: Request, session_id: str, payload: DriveAccountSmsSubmitIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.services.token_refresh_guard import lock_credential_account

    session = get_auth_session(session_id, initiator_user_id=current.user.id)
    if session is None:
        raise ApiError(code="DRIVE_ACCOUNT_AUTH_SESSION_EXPIRED", message="短信会话已失效，请重新获取验证码", http_status=410)
    if session.method != "sms":
        raise bad_request("DRIVE_ACCOUNT_AUTH_METHOD_MISMATCH", "认证方式不匹配")
    adapter = session.adapter
    # Cloud189's saver can commit the replacement in a separate session inside submit_sms.
    previous = db.get(DriveAccount, session.account_id, populate_existing=True)
    before_sms = (previous.config_json, previous.cookie) if previous is not None else None
    epoch = previous.credential_epoch if previous is not None else None
    try:
        with credential_callback_generation(previous):
            adapter.submit_sms(payload.code)
    except ApiError:
        raise
    except Exception as exc:
        from app.services.drive_account_post_probe import format_auth_exception_message

        msg = format_auth_exception_message(exc, prefix="短信验证失败")
        logger.warning("网盘短信验证码校验失败 account_id=%s err=%s", session.account_id, msg)
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action='drive_account.auth_sms_submit',
            target_type='drive_account',
            target_id=str(session.account_id),
            ip=get_client_ip(request),
            user_agent=request.headers.get('user-agent'),
            success=False,
        )
        db.commit()
        raise bad_request("DRIVE_ACCOUNT_AUTH_SMS_FAILED", msg)
    account = lock_credential_account(db, session.account_id)
    if account is None or before_sms is None:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "网盘账号不存在")
    if account.credential_epoch != epoch:
        raise bad_request("DRIVE_ACCOUNT_AUTH_SMS_FAILED", "账号凭证已变更，请重新发起验证")
    was_active = str(getattr(account, "runtime_status", "") or "").strip().lower() == "active"
    was_first_probe = getattr(account, "last_checked_at", None) is None
    config_snapshot = merge_runtime_account_config(account, adapter.export_runtime_config())
    update_drive_account(db, session.account_id, config=config_snapshot,
                         credentials_before_auth=AdapterRegistry.parse_config_json(account.drive_type, *before_sms))
    db.commit()
    delete_auth_session(session_id, initiator_user_id=current.user.id)
    try:
        account = probe_drive_account(db, session.account_id, initiator_user_id=current.user.id)
    except ApiError as exc:
        # 光鸭当前账号信息接口不稳定，短信登录成功后可能在二次 probe 时误判为仍需短信认证。
        if exc.code != "DRIVE_ACCOUNT_AUTH_REQUIRED" or str(session.drive_type or "") != "guangya":
            raise
        account = db.get(DriveAccount, session.account_id)
        if account is None:
            raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "网盘账号不存在")
        from app.services.token_refresh_guard import should_preserve_reauth_on_probe
        if should_preserve_reauth_on_probe(account, db)[0]:
            raise
        from app.services.routing_v2.lifecycle import track_account_changes
        track_account_changes(db)
        phone = config_snapshot.get("phone_number")
        nickname = str(getattr(adapter, "nickname", "") or phone or account.name or "").strip()
        username = str(phone or nickname).strip()
        account.runtime_status, account.last_error, account.probe_fail_count = "active", None, 0
        account.profile_json = json.dumps(
            {
                "drive_type": str(session.drive_type or ""),
                "drive_name": str(getattr(adapter, "DRIVE_NAME", session.drive_type) or session.drive_type or ""),
                "nickname": nickname,
                "username": username,
                "used_space": None, "total_space": None,
                "raw": {"auth_completed": True, "probe_fallback": True},
            },
            ensure_ascii=False,
        )
    audit.write_audit_log(db, actor_user_id=current.user.id, action='drive_account.auth_sms_submit', target_type='drive_account', target_id=str(session.account_id), ip=get_client_ip(request), user_agent=request.headers.get('user-agent'), success=True)
    token_got = bool(getattr(adapter, "last_token_obtained", False)) or bool(
        str(config_snapshot.get("refresh_token") or config_snapshot.get("refreshToken") or "").strip()
    )
    token_pending = bool(getattr(adapter, "last_token_pending", False)) and not token_got
    _write_drive_account_oplog(
        db,
        action="auth_sms_submit",
        status="success" if account.runtime_status == "active" else "partial",
        account_id=int(account.id),
        account_name=account.name,
        drive_type=account.drive_type,
        stage="sms",
        config=config_snapshot,
        extra={"token_got": token_got, "token_pending": token_pending, "runtime_status": account.runtime_status},
    )
    db.commit()
    db.refresh(account)
    try:
        _evict_drive_account_adapter_cache(
            int(account.id),
            drive_type=str(account.drive_type or ""),
            account_name=str(account.name or ""),
        )
    except Exception as exc:
        logger.debug("清理适配器缓存失败 account_id=%s err=%s", account.id, exc)
    _reload_dl302_if_needed(account.drive_type, enabled=bool(account.enabled), account=account)
    from app.services.drive_account_post_probe import trigger_post_auth_cache_refresh

    trigger_post_auth_cache_refresh(
        account,
        was_active=was_active,
        was_first_probe=was_first_probe,
        has_static_cache=bool(extract_dl302_static_cache_base_path(account)),
        source="api.drive_accounts.auth_sms_submit",
        fallback_rebuild=_request_lsdir_cache_rebuild,
    )
    out = _out(account, db=db)
    out.token_pending = token_pending if str(account.drive_type or "") == "cloud189" else None
    return out


@router.post('/{account_id}/sign-in', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_account_sign_in(
    request: Request,
    account_id: int,
    async_mode: bool = Query(False, alias="async"),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if async_mode:
        account = get_drive_account(db, account_id)
        if not AdapterFactory.supports_sign_in(getattr(account, "drive_type", None)):
            meta = AdapterRegistry.get_drive_type_meta(str(getattr(account, "drive_type", "") or "").strip().lower())
            drive_label = str(meta.get("drive_name") or getattr(account, "drive_type", "") or "该网盘").strip()
            raise bad_request(
                "DRIVE_SIGNIN_UNSUPPORTED",
                f"当前网盘（{drive_label}）不支持签到；仅天翼云盘、移动云盘、百度网盘、夸克网盘（需手机 App 参数）支持签到",
            )
        job = submit_drive_account_signin_job(int(account_id))
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action='drive_account.sign_in.submit',
            target_type='drive_account',
            target_id=str(account_id),
            ip=get_client_ip(request),
            user_agent=request.headers.get('user-agent'),
            success=True,
        )
        db.commit()
        return {"ok": True, "async": True, **job}
    try:
        result = sign_in_drive_account(db, account_id)
        audit.write_audit_log(db, actor_user_id=current.user.id, action='drive_account.sign_in', target_type='drive_account', target_id=str(account_id), ip=get_client_ip(request), user_agent=request.headers.get('user-agent'), success=True)
        db.commit()
        return result
    except ApiError as e:
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action='drive_account.sign_in',
            target_type='drive_account',
            target_id=str(account_id),
            ip=get_client_ip(request),
            user_agent=request.headers.get('user-agent'),
            success=False,
            detail=f"{e.code}:{e.message}",
        )
        db.commit()
        raise
    except Exception as e:
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action='drive_account.sign_in',
            target_type='drive_account',
            target_id=str(account_id),
            ip=get_client_ip(request),
            user_agent=request.headers.get('user-agent'),
            success=False,
            detail=str(e)[:500],
        )
        db.commit()
        raise ApiError(code="DRIVE_ACCOUNT_SIGN_IN_FAILED", message="签到失败", http_status=500, detail=str(e))


@router.get('/sign-in-jobs/{job_id}', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def get_account_sign_in_job(job_id: str):
    return get_drive_account_signin_job(job_id)


@router.post('/refresh-profiles', response_model=list[DriveAccountOut], dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_refresh_profiles(request: Request, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    items = refresh_drive_account_profiles(db, owner_user_id=current.user.id)
    audit.write_audit_log(db, actor_user_id=current.user.id, action='drive_account.refresh_profiles', target_type='drive_account', target_id='*', ip=get_client_ip(request), user_agent=request.headers.get('user-agent'), success=True)
    db.commit()
    for item in items:
        db.refresh(item)
    return _accounts_out(db, items)


@router.post('/refresh-profiles/async', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_refresh_profiles_async(
    request: Request,
    payload: dict[str, Any] = Body(default_factory=dict),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """v2.54.0: 异步批量探测全部或指定网盘账号健康状态与容量，彻底避免数十个账号 504 超时。"""
    from app.services.drive_accounts import submit_bulk_drive_probe_job

    raw_ids = payload.get("account_ids") if isinstance(payload, dict) else None
    acc_ids = [int(i) for i in raw_ids if str(i).isdigit()] if isinstance(raw_ids, list) else None
    result = submit_bulk_drive_probe_job(account_ids=acc_ids, owner_user_id=current.user.id)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action='drive_account.refresh_profiles_async',
        target_type='drive_account',
        target_id=','.join(str(x) for x in (acc_ids or ['*']))[:64],
        ip=get_client_ip(request),
        user_agent=request.headers.get('user-agent'),
        success=True,
    )
    db.commit()
    return result


@router.get('/refresh-profiles/status', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_READ))])
def get_refresh_profiles_async_status():
    """查询后台批量探测进度。"""
    from app.services.drive_accounts import get_bulk_drive_probe_status

    return get_bulk_drive_probe_status()


@router.post('/batch-action', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_batch_drive_account_action(
    payload: DriveAccountBatchActionIn,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """v2.54.0: 数十个网盘账号批量操作（enable/disable/probe/update_routing/delete）。"""
    from app.services.drive_accounts import batch_update_drive_accounts, submit_bulk_drive_probe_job
    from app.services.playback_sync import notify_playback_sync

    act = str(payload.action or "").strip().lower()
    if act == "probe":
        res = submit_bulk_drive_probe_job(account_ids=list(payload.account_ids), owner_user_id=current.user.id)
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action='drive_account.batch_probe',
            target_type='drive_account',
            target_id=','.join(str(x) for x in payload.account_ids[:20]),
            ip=get_client_ip(request),
            user_agent=request.headers.get('user-agent'),
            success=True,
        )
        db.commit()
        return {"ok": True, "action": "probe", **res}

    res = batch_update_drive_accounts(
        db, account_ids=list(payload.account_ids), action=act, priority=payload.priority,
        expected_revision=payload.expected_revision, expected_policy_revision=payload.expected_policy_revision,
        dl2_weight=payload.dl2_weight, dl2_max_qps=payload.dl2_max_qps,
        dl2_daily_redirect_limit=payload.dl2_daily_redirect_limit, account_group=payload.account_group,
        proxy_url=payload.proxy_url, clear_proxy=payload.clear_proxy, force_delete=payload.force_delete,
        account_role=payload.account_role, master_account_id=payload.master_account_id, master_playback_policy=payload.master_playback_policy, offload_mode=payload.offload_mode,
        replica_cache_dir=payload.replica_cache_dir, replica_quota_gb=payload.replica_quota_gb, storage_space=payload.storage_space,
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action=f'drive_account.batch_{act}',
        target_type='drive_account',
        target_id=','.join(str(x) for x in res["updated_ids"][:20]),
        ip=get_client_ip(request),
        user_agent=request.headers.get('user-agent'),
        success=True,
        detail=f"updated={res['updated_count']},skipped={len(res['skipped'])}",
    )
    db.commit()
    touched = res.pop("touched_accounts", [])
    extra_evict = res.pop("evict_accounts", [])
    if act == "delete" and touched:
        _cleanup_deleted_accounts_runtime_state([(int(aid), str(dt or ""), str(aname or "")) for aid, dt, aname in touched])
    if touched or extra_evict:
        # M-11 / P1-R8 / v3.1.0 (M-2): 批量合并单次同步并携带新/旧关联主号与降级子号驱逐条目
        role_changed = act == "update_routing" and any(v is not None for v in (payload.account_role, payload.master_account_id, payload.master_playback_policy, payload.offload_mode, payload.storage_space, payload.proxy_url)) or bool(payload.clear_proxy)
        evict_items: list[dict[str, Any]] = [
            {"account_id": int(aid), "drive_type": str(dt or "").strip() or None, "account_name": str(aname or "").strip() or None, "evict_account_links": True, "account_deleted": (act == "delete")}
            for aid, dt, aname in touched
        ]
        seen_ids = {int(x["account_id"]) for x in evict_items}
        for ex in extra_evict:
            ex_aid = int(ex.get("account_id") or 0)
            if ex_aid > 0 and ex_aid not in seen_ids:
                seen_ids.add(ex_aid)
                evict_items.append({"account_id": ex_aid, "drive_type": str(ex.get("drive_type") or "").strip() or None, "account_name": str(ex.get("account_name") or "").strip() or None, "evict_account_links": True, "account_deleted": False})
        notify_playback_sync(
            clear_dl2_cache=(act in {"disable", "delete"} or role_changed),
            account_deleted=(act == "delete"), invalidate_accounts=True, accounts=evict_items,
        )
    return res


@router.post('/batch-import', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_batch_import_drive_accounts(
    payload: DriveAccountBatchImportIn,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """v2.54.0: 批量导入多个网盘账号（适合快速接入数十个 115 / 123 账号）。"""
    from app.services.drive_accounts import batch_import_drive_accounts, submit_bulk_drive_probe_job
    from app.services.playback_sync import notify_playback_sync

    res = batch_import_drive_accounts(
        db,
        items=[item.model_dump() for item in payload.items],
        skip_existing=payload.skip_existing,
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action='drive_account.batch_import',
        target_type='drive_account',
        target_id='*',
        ip=get_client_ip(request),
        user_agent=request.headers.get('user-agent'),
        success=True,
        detail=f"created={res['created_count']},skipped={len(res['skipped'])},errors={len(res['errors'])}",
    )
    db.commit()
    if res["created_ids"]:
        notify_playback_sync(clear_dl2_cache=False, invalidate_accounts=True)
        if payload.probe_after_import:
            res["probe_job"] = submit_bulk_drive_probe_job(account_ids=res["created_ids"], owner_user_id=current.user.id)
    return res


# ── F-078: 可审计的网盘文件浏览、安全移入回收站与还原接口 ──


class DriveTrashIn(BaseModel):
    fids: list[str] = Field(default_factory=list)
    paths: list[str] = Field(default_factory=list)
    dry_run: bool = True
    confirm: bool = False
    permanent: bool = False
    preview_token: str = Field(default="", max_length=64)
    reason: str = Field(default="", max_length=255)


class DriveTrashRestoreIn(BaseModel):
    record_ids: list[str] = Field(default_factory=list)


class DriveNativeTrashCleanIn(BaseModel):
    record_ids: list[str] | None = Field(default=None, max_length=200)
    confirm: bool = False


class SoftDeletePurgeIn(BaseModel):
    account_id: int | None = None


@router.get('/{account_id:int}/files', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_READ))])
def get_drive_account_files(
    account_id: int,
    path: str = Query(default="/"),
    fid: str | None = Query(default=None),
    use_cache: bool = Query(default=False),
):
    """F-078 / M-5: 浏览指定网盘账号目录内容（短会话不持 DB 跨网盘 I/O）。"""
    from app.services.drive_trash import list_drive_account_files_short_session

    return list_drive_account_files_short_session(account_id=account_id, path=path, fid=fid, use_cache=use_cache)


@router.post('/{account_id:int}/trash', dependencies=[Depends(require_permissions_scoped(DRIVE_ACCOUNT_WRITE))])
def post_drive_account_trash(
    request: Request,
    account_id: int,
    payload: DriveTrashIn,
    current: CurrentUser = Depends(get_current_user_scoped),
):
    """F-078: 将指定网盘文件移入网盘回收站（默认 dry_run=true，真实删除需 confirm=true，上限 50 项）。"""
    from app.services.drive_trash import trash_drive_files

    with session_scope() as db:
        res = trash_drive_files(
            db,
            account_id=account_id,
            fids=payload.fids, paths=payload.paths,
            dry_run=payload.dry_run, confirm=payload.confirm,
            permanent=payload.permanent, preview_token=payload.preview_token,
            deleted_by=str(current.user.username or ""),
            reason=str(payload.reason or ""),
            trigger="manual",
        )
        if not payload.dry_run:
            audit.write_audit_log(
                db,
                actor_user_id=current.user.id,
                action='drive_account.trash',
                target_type='drive_account',
                target_id=str(account_id),
                ip=get_client_ip(request),
                user_agent=request.headers.get('user-agent'),
                success=bool(res.get("ok")),
                detail=str(res.get("message") or "")[:200],
            )
    return res


@router.get('/{account_id:int}/trash', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_READ))])
def get_drive_account_trash(
    account_id: int,
    page: int = Query(default=1, ge=1, le=50),
    size: int = Query(default=30, ge=1, le=100),
    scope: str = Query(default="auto"),
    db: Session = Depends(get_db),
):
    """F-078 / D-51: 获取指定网盘账号的回收站或软删隔离区列表（支持 scope=auto|soft_delete|native）。"""
    from app.services.drive_trash import list_drive_trash

    return list_drive_trash(db, account_id=account_id, page=page, size=size, scope=scope)


@router.post('/{account_id:int}/trash/native-clean', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_drive_account_native_trash_clean(
    request: Request,
    account_id: int,
    payload: DriveNativeTrashCleanIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """D-51: 显式确认后彻底清空网盘官方原生回收站（支持单条/批量/全量，不可恢复）。"""
    from app.services.drive_trash import clean_drive_native_recycle

    res = clean_drive_native_recycle(
        db,
        account_id=account_id,
        record_ids=payload.record_ids,
        confirm=bool(payload.confirm),
        trigger="manual",
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action='drive_account.trash.native_clean',
        target_type='drive_account',
        target_id=str(account_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get('user-agent'),
        success=bool(res.get("ok")),
        detail=str(res.get("message") or "")[:200],
    )
    db.commit()
    return res


@router.post('/{account_id:int}/trash/restore', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_drive_account_trash_restore(
    request: Request,
    account_id: int,
    payload: DriveTrashRestoreIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """F-078: 从网盘回收站还原指定记录。"""
    from app.services.drive_trash import restore_drive_trash

    res = restore_drive_trash(db, account_id=account_id, record_ids=payload.record_ids, trigger="manual")
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action='drive_account.trash.restore',
        target_type='drive_account',
        target_id=str(account_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get('user-agent'),
        success=bool(res.get("ok")),
        detail=str(res.get("message") or "")[:200],
    )
    db.commit()
    return res


@router.post('/trash/purge-expired', dependencies=[Depends(require_permissions_scoped(DRIVE_ACCOUNT_WRITE))])
def post_purge_expired_soft_deletes(
    request: Request,
    payload: SoftDeletePurgeIn | None = None,
    current: CurrentUser = Depends(get_current_user_scoped),
):
    """R2-152: 手动触发到期软删除记录真删清理（默认定时任务也会每日自动执行）。"""
    from app.services.drive_trash import purge_expired_soft_delete_items

    body = payload or SoftDeletePurgeIn()
    res = purge_expired_soft_delete_items(account_id=body.account_id, trigger="manual")
    try:
        with session_scope() as db:
            audit.write_audit_log(
                db,
                actor_user_id=current.user.id,
                action='drive_account.soft_delete.purge',
                target_type='soft_delete', target_id=str(body.account_id) if body.account_id is not None else 'all',
                ip=get_client_ip(request),
                user_agent=request.headers.get('user-agent'),
                success=bool(res.get("ok")),
                detail=str(res.get("message") or "")[:200],
            )
    except Exception as exc:
        logger.warning("软删清理已执行，审计失败 err=%s", type(exc).__name__)
    return res


class Drive115LifeDeltaIn(BaseModel):
    since_ts: int | None = Field(default=None, ge=0)
    lookback_hours: int | None = Field(default=None, ge=1, le=168)
    reset_cursor: bool = False
    trigger_strm: bool = True


class Drive115LifeCheckIn(BaseModel):
    lookback_hours: int = Field(default=24, ge=1, le=168)
    ensure_enable: bool = True


@router.get('/{account_id:int}/115-life-status', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_READ))])
def get_drive_account_115_life_status(account_id: int):
    """v2.48.1: 查询 115 账号生活事件配置、双游标、405 通道状态与最近 50 条事件流水。"""
    from app.services.lsdir_engine.delta_115 import get_115_life_status_for_api

    return get_115_life_status_for_api(account_id=account_id)


@router.post('/{account_id:int}/115-life-check', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_drive_account_115_life_check(
    request: Request,
    account_id: int,
    payload: Drive115LifeCheckIn | None = None,
    current: CurrentUser = Depends(get_current_user),
):
    """v2.48.1: 115 生活事件一键体检诊断（校验登录态、自动开启最近操作开关并预览近期事件，无 Depends(get_db) 跨网盘 I/O）。"""
    from app.services.lsdir_engine.delta_115 import check_115_life_health_for_api

    body = payload or Drive115LifeCheckIn()
    return check_115_life_health_for_api(
        account_id=account_id,
        lookback_hours=int(body.lookback_hours),
        ensure_enable=bool(body.ensure_enable),
        actor_user_id=current.user.id,
        ip=get_client_ip(request),
        user_agent=request.headers.get('user-agent'),
    )


@router.post('/{account_id:int}/115-life-delta', dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def post_drive_account_115_life_delta(
    request: Request,
    account_id: int,
    payload: Drive115LifeDeltaIn | None = None,
    current: CurrentUser = Depends(get_current_user),
):
    """v2.48.0: 触发 115 生活事件（life_behavior）秒级增量同步（独立短会话，绝不持 Depends(get_db) 跨网盘 I/O）。"""
    from app.services.lsdir_engine.delta_115 import run_115_life_delta_for_api

    body = payload or Drive115LifeDeltaIn()
    return run_115_life_delta_for_api(
        account_id=account_id,
        since_ts=body.since_ts,
        lookback_hours=body.lookback_hours,
        reset_cursor=bool(body.reset_cursor),
        trigger_strm=bool(body.trigger_strm),
        actor_user_id=current.user.id,
        ip=get_client_ip(request),
        user_agent=request.headers.get('user-agent'),
    )
