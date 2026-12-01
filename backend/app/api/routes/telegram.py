"""v2.36.0: Telegram 机器人控制台与 Telegram 个人账号（MTProto）群组监控 REST API（挂载于 `/api/telegram`）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.net_safety import is_masked_secret_placeholder
from app.core.permissions import NOTIFY_READ, NOTIFY_WRITE, TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.models.telegram_bot_state import TelegramBotState
from app.services import audit, telegram_capture, telegram_user_monitor
from app.services.notifications.settings import (
    get_runtime_notification_config,
    mask_notification_config,
    update_notification_setting,
)
from app.services.telegram_bot.client import TelegramBotClient
from app.services.telegram_bot.config import load_telegram_bot_config

router = APIRouter()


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

    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="telegram.bot.config.update",
        target_type="telegram_bot",
        target_id="default",
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return get_telegram_bot_config_api(db)


@router.get("/bot/status", dependencies=[Depends(require_permissions(NOTIFY_READ))])
def get_telegram_bot_status_api(db: Session = Depends(get_db)) -> dict[str, Any]:
    cfg = load_telegram_bot_config(db)
    state = db.get(TelegramBotState, 1)
    return {
        "enabled": cfg.enabled,
        "channel_enabled": cfg.channel_enabled,
        "has_token": bool(cfg.token),
        "user_id": cfg.user_id,
        "last_update_id": int(getattr(state, "last_update_id", 0) or 0) if state else 0,
        "last_polled_at": state.last_polled_at.isoformat() if (state and state.last_polled_at) else None,
        "last_error": getattr(state, "last_error", None) if state else None,
    }


@router.post("/bot/test", dependencies=[Depends(require_permissions(NOTIFY_WRITE))])
def post_telegram_bot_test_api(db: Session = Depends(get_db)) -> dict[str, Any]:
    cfg = load_telegram_bot_config(db)
    if not cfg.enabled:
        return {"ok": False, "message": "请先配置 TG_BOT_TOKEN、管理员 User ID 并启用 Telegram 机器人"}
    try:
        client = TelegramBotClient(cfg)
        res = client.send_message(
            chat_id=cfg.user_id,
            text="✅ cloudautostrm Telegram 机器人连接测试成功！现在可直接发送磁力链接或网盘分享链接实现自动离线/转存。",
        )
        return {"ok": True, "message_id": res.get("message_id"), "message": "测试消息发送成功"}
    except Exception as exc:
        return {"ok": False, "message": f"测试发送失败：{exc}"}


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
        ip=request.client.host if request.client else None,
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
            ip=request.client.host if request.client else None,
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
        ip=request.client.host if request.client else None,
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
