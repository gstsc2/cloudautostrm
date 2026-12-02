"""v2.36.0: Telegram 机器人控制台与 Telegram 个人账号（MTProto）群组监控 REST API（挂载于 `/api/telegram`）。"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.net_safety import is_masked_secret_placeholder, get_client_ip
from app.core.permissions import NOTIFY_READ, NOTIFY_WRITE, TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.extensions.runtime.telegram_bot_manager import telegram_bot_manager
from app.models.operation_log import OperationLog
from app.models.telegram_bot_state import TelegramBotState
from app.services import audit, operation_logs, telegram_capture, telegram_user_monitor
from app.services.notifications.settings import (
    get_runtime_notification_config,
    mask_notification_config,
    update_notification_setting,
)
from app.services.telegram_bot.client import TelegramBotClient
from app.services.telegram_bot.config import (
    humanize_telegram_error,
    load_telegram_bot_config,
    sanitize_telegram_error,
)
from app.services.telegram_bot.session_store import mark_poll_error, mark_polled

router = APIRouter()
logger = logging.getLogger(__name__)


class TelegramBotConfigIn(BaseModel):
    enabled: bool | None = None
    token: str | None = Field(default=None, max_length=256)
    user_id: str | None = Field(default=None, max_length=64)
    api_host: str | None = Field(default=None, max_length=256)
    proxy_scheme: str | None = Field(default=None, max_length=32)
    proxy_host: str | None = Field(default=None, max_length=256)
    proxy_port: str | None = Field(default=None, max_length=16)
    proxy_auth: str | None = Field(default=None, max_length=256)
    auto_save_enabled: bool | None = None
    allowed_chat_ids: list[str] | None = None
    include_keywords: list[str] | None = None
    exclude_keywords: list[str] | None = None
    offline_account_name: str | None = Field(default=None, max_length=128)
    offline_savepath: str | None = Field(default=None, max_length=1024)
    share_savepath: str | None = Field(default=None, max_length=1024)
    share_account_map: dict[str, str] | None = None
    auto_execute_share: bool | None = None
    reply_in_chat: bool | None = None


class TelegramUserMonitorConfigIn(BaseModel):
    enabled: bool | None = None
    api_id: str | None = Field(default=None, max_length=64)
    api_hash: str | None = Field(default=None, max_length=128)
    phone: str | None = Field(default=None, max_length=32)
    proxy_scheme: str | None = Field(default=None, max_length=32)
    proxy_host: str | None = Field(default=None, max_length=256)
    proxy_port: str | None = Field(default=None, max_length=16)
    proxy_username: str | None = Field(default=None, max_length=128)
    proxy_password: str | None = Field(default=None, max_length=256)
    monitored_chats: list[dict[str, Any]] | None = None
    include_keywords: list[str] | None = None
    exclude_keywords: list[str] | None = None
    offline_account_name: str | None = Field(default=None, max_length=128)
    offline_savepath: str | None = Field(default=None, max_length=1024)
    share_savepath: str | None = Field(default=None, max_length=1024)
    auto_execute_share: bool | None = None


class TelegramUserAuthSendCodeIn(BaseModel):
    api_id: str = Field(default="", max_length=64)
    api_hash: str = Field(default="", max_length=128)
    phone: str = Field(..., min_length=5, max_length=32)
    proxy_scheme: str = Field(default="", max_length=32)
    proxy_host: str = Field(default="", max_length=256)
    proxy_port: str = Field(default="", max_length=16)
    proxy_username: str = Field(default="", max_length=128)
    proxy_password: str = Field(default="", max_length=256)


class TelegramUserAuthVerifyIn(BaseModel):
    session_id: str = Field(..., min_length=4, max_length=64)
    code: str = Field(default="", max_length=32)
    password: str = Field(default="", max_length=256)


class TelegramUserScanRecentIn(BaseModel):
    limit_per_chat: int = Field(default=20, ge=1, le=100)
    dry_run: bool = False


class TelegramExtractTestIn(BaseModel):
    text: str = Field(..., min_length=1, max_length=8192)
    dry_run: bool = True


@router.get("/bot/config", dependencies=[Depends(require_permissions(NOTIFY_READ))])
def get_telegram_bot_config_api(db: Session = Depends(get_db)) -> dict[str, Any]:
    notif_raw = get_runtime_notification_config(db)
    notif_masked = mask_notification_config(notif_raw)
    cap_cfg = telegram_capture.get_capture_config(db)
    bot_cfg = load_telegram_bot_config(db)
    return {
        "enabled": bot_cfg.channel_enabled,
        "configured": bot_cfg.enabled,
        "token": notif_masked.get("TG_BOT_TOKEN") or "",
        "user_id": str(notif_raw.get("TG_USER_ID") or ""),
        "api_host": str(notif_raw.get("TG_API_HOST") or "https://api.telegram.org"),
        "proxy_scheme": str(notif_raw.get("TG_PROXY_SCHEME") or ""),
        "proxy_host": str(notif_raw.get("TG_PROXY_HOST") or ""),
        "proxy_port": str(notif_raw.get("TG_PROXY_PORT") or ""),
        "proxy_auth": notif_masked.get("TG_PROXY_AUTH") or "",
        **cap_cfg,
    }


@router.put("/bot/config", dependencies=[Depends(require_permissions(NOTIFY_WRITE))])
def put_telegram_bot_config_api(
    request: Request,
    payload: TelegramBotConfigIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    data = payload.model_dump(exclude_unset=True)
    existing_notif = get_runtime_notification_config(db)
    notif_patch = dict(existing_notif)
    if "enabled" in data:
        ch_map = dict(notif_patch.get("__channel_enabled") or {})
        ch_map["telegram"] = bool(data["enabled"])
        notif_patch["__channel_enabled"] = ch_map
    field_map = {
        "token": "TG_BOT_TOKEN",
        "user_id": "TG_USER_ID",
        "api_host": "TG_API_HOST",
        "proxy_scheme": "TG_PROXY_SCHEME",
        "proxy_host": "TG_PROXY_HOST",
        "proxy_port": "TG_PROXY_PORT",
        "proxy_auth": "TG_PROXY_AUTH",
    }
    for src_k, dst_k in field_map.items():
        if src_k in data and data[src_k] is not None:
            val = str(data[src_k]).strip()
            if is_masked_secret_placeholder(val):
                continue
            notif_patch[dst_k] = val
    update_notification_setting(db, config=notif_patch)

    cap_fields = {
        k: data[k]
        for k in (
            "auto_save_enabled",
            "allowed_chat_ids",
            "include_keywords",
            "exclude_keywords",
            "offline_account_name",
            "offline_savepath",
            "share_savepath",
            "share_account_map",
            "auto_execute_share",
            "reply_in_chat",
        )
        if k in data
    }
    if cap_fields:
        telegram_capture.save_capture_config(db, cap_fields)

    bot_cfg = load_telegram_bot_config(db)
    operation_logs.write_operation_log(
        db,
        module="telegram",
        action="bot_config",
        status="success",
        trigger="manual",
        target_type="telegram_bot",
        target_id="default",
        target_name="Telegram 机器人",
        summary=f"已保存机器人配置（启用={bot_cfg.enabled}，出口={bot_cfg.proxy_summary}）",
        detail={
            "enabled": bot_cfg.enabled,
            "channel_enabled": bot_cfg.channel_enabled,
            "has_token": bool(bot_cfg.token),
            "user_id": bot_cfg.user_id,
            "proxy_source": bot_cfg.proxy_source,
            "proxy_summary": bot_cfg.proxy_summary,
        },
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="telegram.bot.config.update",
        target_type="telegram_bot",
        target_id="default",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    telegram_bot_manager.reload()
    return get_telegram_bot_config_api(db)


@router.get("/bot/status", dependencies=[Depends(require_permissions(NOTIFY_READ))])
def get_telegram_bot_status_api(db: Session = Depends(get_db)) -> dict[str, Any]:
    cfg = load_telegram_bot_config(db)
    state = db.get(TelegramBotState, 1)
    raw_err = getattr(state, "last_error", None) if state else None
    safe_err = sanitize_telegram_error(raw_err) or None
    err_hint = humanize_telegram_error(safe_err) if safe_err else None
    polled_at = state.last_polled_at.isoformat() + "Z" if (state and state.last_polled_at) else None
    if polled_at and polled_at.endswith("+00:00Z"):
        polled_at = polled_at[:-7] + "Z"
    return {
        "enabled": cfg.enabled,
        "channel_enabled": cfg.channel_enabled,
        "has_token": bool(cfg.token),
        "user_id": cfg.user_id,
        "proxy_source": cfg.proxy_source,
        "proxy_summary": cfg.proxy_summary,
        "healthy": bool(cfg.enabled and polled_at and not safe_err),
        "last_update_id": int(getattr(state, "last_update_id", 0) or 0) if state else 0,
        "last_polled_at": polled_at,
        "last_error": safe_err,
        "last_error_hint": err_hint,
    }


@router.post("/bot/test", dependencies=[Depends(require_permissions(NOTIFY_WRITE))])
def post_telegram_bot_test_api(db: Session = Depends(get_db)) -> dict[str, Any]:
    cfg = load_telegram_bot_config(db)
    if not cfg.enabled:
        missing: list[str] = []
        if not cfg.channel_enabled:
            missing.append("未开启「启用机器人」开关")
        if not cfg.token:
            missing.append("缺少 Bot Token")
        if not cfg.user_id:
            missing.append("缺少有效的数字管理员 User ID")
        msg = "无法测试：" + ("；".join(missing) if missing else "请先保存 Telegram 机器人配置")
        return {
            "ok": False,
            "step": "config",
            "proxy_source": cfg.proxy_source,
            "proxy_summary": cfg.proxy_summary,
            "message": msg,
            "raw_error": None,
        }

    client = TelegramBotClient(cfg)
    bot_username = ""
    bot_name = ""
    # 第 1 步：调用 getMe 校验网络/代理与 Bot Token
    try:
        me = client.get_me()
        bot_username = str(me.get("username") or "").strip()
        bot_name = str(me.get("first_name") or "").strip()
    except Exception as exc:
        from app.services.telegram_bot.config import is_telegram_api_business_error

        safe_err = sanitize_telegram_error(str(exc))
        hint = humanize_telegram_error(safe_err)
        api_reached = is_telegram_api_business_error(safe_err)
        summary_text = (
            f"测试连接失败（getMe，已连通 Telegram API）：{hint}"
            if api_reached
            else f"测试连接失败（getMe，出口：{cfg.proxy_summary}）：{hint}"
        )
        msg_text = (
            f"已连通 Telegram API，但校验机器人失败：{hint}"
            if api_reached
            else f"连接机器人失败（出口：{cfg.proxy_summary}）：{hint}"
        )
        mark_poll_error(db, safe_err)
        operation_logs.write_operation_log(
            db,
            module="telegram",
            action="bot_test",
            status="failed",
            trigger="manual",
            target_type="telegram_bot",
            target_id="default",
            target_name="Telegram 机器人测试",
            summary=summary_text,
            error_message=safe_err,
            detail={"step": "getMe", "proxy_source": cfg.proxy_source, "proxy_summary": cfg.proxy_summary},
        )
        db.commit()
        return {
            "ok": False,
            "step": "getMe",
            "proxy_source": cfg.proxy_source,
            "proxy_summary": cfg.proxy_summary,
            "message": msg_text,
            "raw_error": safe_err,
        }

    # 第 2 步：向管理员 User ID 发送测试消息
    try:
        res = client.send_message(
            chat_id=cfg.user_id,
            text="✅ cloudautostrm Telegram 机器人连接测试成功！现在可直接发送磁力链接或网盘分享链接实现自动离线/转存。",
        )
        mark_polled(db)
        bot_tag = f"@{bot_username}" if bot_username else (bot_name or "Bot")
        ok_msg = f"测试消息发送成功（机器人 {bot_tag}，出口：{cfg.proxy_summary}）"
        operation_logs.write_operation_log(
            db,
            module="telegram",
            action="bot_test",
            status="success",
            trigger="manual",
            target_type="telegram_bot",
            target_id="default",
            target_name="Telegram 机器人测试",
            summary=ok_msg,
            detail={
                "step": "sendMessage",
                "bot_username": bot_username,
                "message_id": res.get("message_id"),
                "proxy_source": cfg.proxy_source,
                "proxy_summary": cfg.proxy_summary,
            },
        )
        db.commit()
        telegram_bot_manager.reload()
        return {
            "ok": True,
            "step": "sendMessage",
            "bot_username": bot_username or None,
            "bot_name": bot_name or None,
            "message_id": res.get("message_id"),
            "proxy_source": cfg.proxy_source,
            "proxy_summary": cfg.proxy_summary,
            "message": ok_msg,
            "raw_error": None,
        }
    except Exception as exc:
        safe_err = sanitize_telegram_error(str(exc))
        hint = humanize_telegram_error(safe_err)
        bot_tag = f"@{bot_username}" if bot_username else (bot_name or "Bot")
        mark_poll_error(db, safe_err)
        operation_logs.write_operation_log(
            db,
            module="telegram",
            action="bot_test",
            status="failed",
            trigger="manual",
            target_type="telegram_bot",
            target_id="default",
            target_name="Telegram 机器人测试",
            summary=f"机器人 {bot_tag} 已连通，但发消息给 {cfg.user_id} 失败：{hint}",
            error_message=safe_err,
            detail={
                "step": "sendMessage",
                "bot_username": bot_username,
                "user_id": cfg.user_id,
                "proxy_source": cfg.proxy_source,
                "proxy_summary": cfg.proxy_summary,
            },
        )
        db.commit()
        return {
            "ok": False,
            "step": "sendMessage",
            "bot_username": bot_username or None,
            "bot_name": bot_name or None,
            "proxy_source": cfg.proxy_source,
            "proxy_summary": cfg.proxy_summary,
            "message": f"机器人 {bot_tag} 已连通，但发送测试消息失败：{hint}",
            "raw_error": safe_err,
        }


@router.get("/logs", dependencies=[Depends(require_permissions(TASK_READ))])
def get_telegram_logs_api(
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """v2.37.13: 获取 Telegram 机器人与群组监控的运行与诊断日志（已脱敏，按时间倒序）。"""
    rows = list(
        db.scalars(
            select(OperationLog)
            .where(OperationLog.module == "telegram")
            .order_by(OperationLog.id.desc())
            .limit(limit)
        ).all()
    )
    items: list[dict[str, Any]] = []
    for r in rows:
        dt = r.started_at or r.finished_at
        created = dt.isoformat() + "Z" if dt else None
        if created and created.endswith("+00:00Z"):
            created = created[:-7] + "Z"
        detail_obj: dict[str, Any] = {}
        if r.detail_json:
            try:
                parsed = json.loads(r.detail_json)
                if isinstance(parsed, dict):
                    detail_obj = parsed
            except Exception as exc:
                logger.debug("parse telegram log detail_json failed id=%s: %s", r.id, exc)
        items.append(
            {
                "id": int(r.id),
                "created_at": created,
                "action": str(r.action or ""),
                "status": str(r.status or ""),
                "trigger": str(r.trigger or ""),
                "summary": sanitize_telegram_error(r.summary),
                "error_message": sanitize_telegram_error(r.error_message) or None,
                "detail": detail_obj,
            }
        )
    return {"items": items}


@router.get("/user-monitor/config", dependencies=[Depends(require_permissions(TASK_READ))])
def get_tg_user_monitor_config_api(db: Session = Depends(get_db)) -> dict[str, Any]:
    return telegram_user_monitor.get_user_monitor_config(db)


@router.put("/user-monitor/config", dependencies=[Depends(require_permissions(TASK_WRITE))])
def put_tg_user_monitor_config_api(
    request: Request,
    payload: TelegramUserMonitorConfigIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    cfg = telegram_user_monitor.update_user_monitor_config(db, payload.model_dump(exclude_unset=True))
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="telegram.user_monitor.config.update",
        target_type="telegram_user_monitor",
        target_id="default",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    telegram_user_monitor.telegram_user_monitor_manager.reload()
    return cfg


@router.get("/user-monitor/status", dependencies=[Depends(require_permissions(TASK_READ))])
def get_tg_user_monitor_status_api(db: Session = Depends(get_db)) -> dict[str, Any]:
    return telegram_user_monitor.telegram_user_monitor_manager.get_status(db)


@router.post("/user-monitor/auth/send-code", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_tg_user_auth_send_code(
    payload: TelegramUserAuthSendCodeIn,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return telegram_user_monitor.start_user_auth_send_code(
        db,
        api_id=payload.api_id,
        api_hash=payload.api_hash,
        phone=payload.phone,
        proxy_scheme=payload.proxy_scheme,
        proxy_host=payload.proxy_host,
        proxy_port=payload.proxy_port,
        proxy_username=payload.proxy_username,
        proxy_password=payload.proxy_password,
    )


@router.post("/user-monitor/auth/verify", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_tg_user_auth_verify(
    request: Request,
    payload: TelegramUserAuthVerifyIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    res = telegram_user_monitor.verify_user_auth_code(
        db,
        session_id=payload.session_id,
        code=payload.code,
        password=payload.password,
    )
    if res.get("ok"):
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action="telegram.user_monitor.login",
            target_type="telegram_user_monitor",
            target_id="default",
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            success=True,
        )
        db.commit()
        telegram_user_monitor.telegram_user_monitor_manager.reload()
    return res


@router.post("/user-monitor/auth/logout", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_tg_user_auth_logout(
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    res = telegram_user_monitor.logout_user_monitor(db)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="telegram.user_monitor.logout",
        target_type="telegram_user_monitor",
        target_id="default",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return res


@router.get("/user-monitor/dialogs", dependencies=[Depends(require_permissions(TASK_READ))])
def get_tg_user_dialogs(
    limit: int = Query(default=100, ge=1, le=200),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return {"items": telegram_user_monitor.list_user_dialogs(db, limit=limit)}


@router.post("/user-monitor/scan-recent", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_tg_user_scan_recent(
    payload: TelegramUserScanRecentIn,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return telegram_user_monitor.scan_recent_monitored_messages(
        db,
        limit_per_chat=payload.limit_per_chat,
        dry_run=payload.dry_run,
    )


@router.get("/captures", dependencies=[Depends(require_permissions(TASK_READ))])
def get_tg_captures(
    limit: int = Query(default=100, ge=1, le=200),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return {"items": telegram_capture.list_capture_history(db, limit=limit)}


@router.post("/captures/{capture_id}/retry", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_tg_capture_retry(
    capture_id: str,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    rec = telegram_capture.retry_capture_item(db, capture_id)
    db.commit()
    return rec


@router.post("/captures/test-extract", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_tg_capture_test_extract(
    payload: TelegramExtractTestIn,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    res = telegram_capture.process_captured_message(
        db,
        source="manual_test",
        chat_id="web_test",
        chat_title="Web 文本测试",
        message_id="0",
        text=payload.text,
        dry_run=payload.dry_run,
    )
    if not payload.dry_run:
        db.commit()
    return res
