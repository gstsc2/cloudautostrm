from __future__ import annotations

import json
import logging
import re
import secrets

logger = logging.getLogger(__name__)

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, get_current_user_scoped, require_permissions, require_permissions_scoped
from app.core.errors import unauthorized
from app.core.settings import settings
from app.core.permissions import NOTIFY_READ, NOTIFY_WRITE
from app.db.session import get_db
from app.schemas.notification import NotificationConfigOut, NotificationConfigUpdateIn, NotificationRuntimeIn, NotificationTestIn, NotificationTestOut
from app.core.net_safety import get_client_ip
from app.services import audit
from app.services.system_config_store import read_config_raw, write_config_raw
from app.services.notifications import legacy_notify, risk_alerts
from app.services.notifications.sender import (
    DEFAULT_NOTIFY_TEMPLATES,
    NOTIFY_TEMPLATES_KEY,
    load_notify_templates,
    render_event_message,
    send_runtime,
    send_test,
)
from app.services.notifications.settings import (
    get_or_create_notification_setting,
    get_runtime_notification_config,
    load_notification_config,
    mask_notification_config,
    update_notification_setting,
)


router = APIRouter(lifespan=risk_alerts.lifespan)


@router.get("/risk-alerts-config", dependencies=[Depends(require_permissions(NOTIFY_READ))])
def get_risk_alerts_config(db: Session = Depends(get_db)) -> risk_alerts.RiskAlertConfig:
    return risk_alerts.get_config(db)


@router.put("/risk-alerts-config", dependencies=[Depends(require_permissions(NOTIFY_WRITE))])
def put_risk_alerts_config(payload: risk_alerts.RiskAlertConfig, request: Request,
                           current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    return risk_alerts.save_config(db, payload, current.user.id, get_client_ip(request))


def _require_internal_runtime_token(request: Request) -> None:
    expected = str(settings.internal_runtime_notify_token or "").strip()
    provided = str(request.headers.get("x-internal-token") or "").strip()
    if not expected or not provided or not secrets.compare_digest(provided, expected):
        raise unauthorized("NOTIFY_INTERNAL_TOKEN_INVALID", "内部通知凭证无效")


@router.get("/config", response_model=NotificationConfigOut, dependencies=[Depends(require_permissions(NOTIFY_READ))])
def get_notification_config(db: Session = Depends(get_db)):
    item = get_or_create_notification_setting(db)
    config = mask_notification_config(get_runtime_notification_config(db))
    return NotificationConfigOut(
        config=config,
        default_config=dict(legacy_notify.DEFAULT_PUSH_CONFIG),
        updated_at=item.updated_at,
    )


_AUTO_ENABLE_EVENTS_ON_FIRST_CHANNEL: tuple[str, ...] = (
    "task_done",
    "organize_failed",
    "reconcile_partial",
    "library_health_weekly",
)
_URL_TOKEN_REDACT_RE = re.compile(r"https?://[^\s'\"<>]+", re.I)
_KEYVAL_SECRET_REDACT_RE = re.compile(r"(?i)(token|key|secret|password|passwd|auth)=([^&\s,;]+)")


def _sanitize_notify_error(raw: str | None) -> str:
    text = str(raw or "").strip()
    if not text:
        return "未知原因"
    text = _URL_TOKEN_REDACT_RE.sub("[REDACTED_URL]", text)
    text = _KEYVAL_SECRET_REDACT_RE.sub(r"\1=[REDACTED]", text)
    return text[:160]


@router.patch("/config", response_model=NotificationConfigOut, dependencies=[Depends(require_permissions(NOTIFY_WRITE))])
def patch_notification_config(
    request: Request,
    payload: NotificationConfigUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # T19.2: 记录保存前的已启用渠道数，若从 0 → >0 且事件模板仍为出厂默认，自动显式启用 4 个关键事件
    before_item = get_or_create_notification_setting(db)
    before_enabled = len(legacy_notify.list_enabled_channel_ids(load_notification_config(before_item)))

    item = update_notification_setting(db, config=payload.config)
    after_cfg = load_notification_config(item)
    after_enabled = len(legacy_notify.list_enabled_channel_ids(after_cfg))

    auto_enabled_events: list[str] = []
    if before_enabled == 0 and after_enabled > 0:
        if read_config_raw(db, _NOTIFY_TEMPLATES_KEY) is None:
            tpl_data = load_notify_templates(db)
            events_map = dict(tpl_data.get("events") or {})
            for ek in _AUTO_ENABLE_EVENTS_ON_FIRST_CHANNEL:
                if ek in events_map and isinstance(events_map[ek], dict):
                    events_map[ek] = {**events_map[ek], "enabled": True}
                    auto_enabled_events.append(ek)
            tpl_data["events"] = events_map
            write_config_raw(db, _NOTIFY_TEMPLATES_KEY, tpl_data)

    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="notify.config.update",
        target_type="notification_setting",
        target_id="config",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"enabled={before_enabled}->{after_enabled} auto_events={len(auto_enabled_events)}",
    )
    db.commit()
    db.refresh(item)
    config = mask_notification_config(load_notification_config(item))
    return NotificationConfigOut(
        config=config,
        default_config=dict(legacy_notify.DEFAULT_PUSH_CONFIG),
        updated_at=item.updated_at,
        auto_enabled_events=auto_enabled_events,
    )


@router.post("/test", response_model=NotificationTestOut, dependencies=[Depends(require_permissions_scoped(NOTIFY_WRITE))])
def post_notification_test(
    request: Request,
    payload: NotificationTestIn,
    current: CurrentUser = Depends(get_current_user_scoped),
    db: Session = Depends(get_db),
):
    from app.core.errors import bad_request
    from app.core.outbound import load_outbound_proxy_config

    load_outbound_proxy_config(db)
    config = get_runtime_notification_config(db)
    configured_ids = legacy_notify.list_configured_channel_ids(config)

    # R2-104: 显式传了 channels 时，只要渠道存在且已填凭据即可测试（允许“先测试再启用”），仅未识别或未配置时返回 400
    requested_raw = [str(x or "").strip() for x in (payload.channels or []) if str(x or "").strip()]
    send_cfg = dict(config)
    if requested_raw:
        normalized_req = [legacy_notify.normalize_channel_id(x) for x in requested_raw]
        matched = [cid for cid in normalized_req if cid and cid in configured_ids]
        if not matched:
            raise bad_request(
                "CHANNEL_ID_UNKNOWN",
                f"指定的通知渠道未识别或尚未配置凭据：{', '.join(requested_raw)}",
                detail=json.dumps({"requested": requested_raw, "configured": configured_ids}, ensure_ascii=False),
            )
        ch_map = dict(send_cfg.get("__channel_enabled") or {}) if isinstance(send_cfg.get("__channel_enabled"), dict) else {}
        for cid in matched:
            ch_map[cid] = True
        send_cfg["__channel_enabled"] = ch_map

    test_title = str(payload.title or "").strip() or "测试通知"
    test_content = str(payload.content or "").strip() or "这是一条来自 cloudautostrm 的测试消息。"
    if payload.event_key:
        sample_ctx = {
            "task_name": "测试任务",
            "workflow_name": "测试工作流",
            "episode": "S01E01",
            "count": 3,
            "applied": 3,
            "skipped": 0,
            "redundant": 0,
            "checked": 50,
            "broken": 1,
            "status": "success",
            "reason": "这是一条事件模板测试消息",
            "error": "示例错误原因",
            "account": "夸克",
            "account_name": "夸克",
            **(payload.ctx or {}),
        }
        rendered = render_event_message(
            db,
            payload.event_key,
            ctx=sample_ctx,
            default_title=test_title,
            default_content=test_content,
            ignore_disabled=True,
        )
        if rendered is not None:
            test_title, test_content = rendered

    candidates = matched if requested_raw else legacy_notify.list_enabled_channel_ids(send_cfg)
    targets = candidates
    if payload.event_key or len(requested_raw) != 1:
        category = legacy_notify.resolve_event_category(payload.event_key, payload.ctx)
        targets = [cid for cid in candidates if legacy_notify.channel_accepts_category(send_cfg, cid, category)]
    skipped = bool(candidates and not targets)
    db.close()  # 网络测试前释放读取连接，写审计时再开启事务。
    results = send_test(test_title, test_content, config=send_cfg, channels=targets) if targets else []
    ok_channels: list[str] = []
    fail_parts: list[str] = []
    for r in results:
        ch_name = str(getattr(r, "channel", r.get("channel") if isinstance(r, dict) else "unknown") or "unknown")
        is_ok = bool(getattr(r, "ok", r.get("ok") if isinstance(r, dict) else False))
        if is_ok:
            ok_channels.append(ch_name)
        else:
            raw_err = getattr(r, "error", r.get("error") if isinstance(r, dict) else None)
            fail_parts.append(f"{ch_name}({_sanitize_notify_error(raw_err)})")
    ok_count = len(ok_channels)
    if skipped:
        op_status = "skipped"
        op_summary = "所选渠道未订阅该通知类别，已跳过测试推送"
    elif not results:
        op_status = "failed"
        op_summary = "测试推送失败：没有启用的通知渠道"
    else:
        op_status = "success" if ok_count == len(results) and ok_count > 0 else "failed"
        parts = [f"成功 {ok_count}/{len(results)} 个渠道"]
        if ok_channels:
            parts.append(f"成功：{', '.join(ok_channels)}")
        if fail_parts:
            parts.append(f"失败原因：{'; '.join(fail_parts)}")
        op_summary = "；".join(parts)[:400]

    # T19.3: 无论成功失败都落 operation_logs(module="notify", action="test")，且不泄露明文 URL/token
    try:
        from app.services import operation_logs

        operation_logs.write_operation_log(
            db,
            module="notify",
            action="test",
            status=op_status,
            trigger="manual",
            target_type="notification_setting",
            target_id="config",
            target_name=test_title[:128],
            summary=op_summary,
            detail={
                "ok_count": ok_count,
                "total": len(results),
                "ok_channels": ok_channels,
                "failed": fail_parts,
            },
            error_message=("; ".join(fail_parts)[:400] if fail_parts else None),
        )
    except Exception as log_exc:
        logger.debug("写入 notify.test 运行日志失败: %s", log_exc)

    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="notify.test.send",
        target_type="notification_setting",
        target_id="config",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=ok_count > 0,
        detail=f"channels={len(results)} ok={ok_count} filter={'1' if payload.channels else '0'}",
    )
    db.commit()
    if not results:
        return NotificationTestOut(
            ok=False,
            message=op_summary if skipped else "没有启用的通知渠道，请先在通知配置中开启并填写至少一个推送渠道",
            results=[],
        )
    return NotificationTestOut(
        ok=ok_count > 0,
        message=f"测试推送完成：成功 {ok_count}/{len(results)} 个渠道",
        results=results,
    )


@router.post("/internal/runtime", response_model=NotificationTestOut)
def post_internal_runtime_notification(
    request: Request,
    payload: NotificationRuntimeIn,
    db: Session = Depends(get_db),
):
    _require_internal_runtime_token(request)
    results = send_runtime(
        db,
        payload.title,
        payload.content,
        channels=payload.channels,
        event_key=payload.event_key,
        ctx=payload.ctx,
    )
    if not results:
        return NotificationTestOut(
            ok=False,
            message="没有启用的通知渠道，请先在通知配置中开启并填写至少一个推送渠道",
            results=[],
        )
    ok_count = sum(1 for r in results if bool(getattr(r, "ok", r.get("ok") if isinstance(r, dict) else False)))
    return NotificationTestOut(
        ok=ok_count > 0,
        message=f"测试推送完成：成功 {ok_count}/{len(results)} 个渠道",
        results=results,
    )


# ---------------------------------------------------------------- F-042 通知中心升级：渠道检测与模板/事件矩阵

_NOTIFY_TEMPLATES_KEY = NOTIFY_TEMPLATES_KEY
_DEFAULT_NOTIFY_TEMPLATES = DEFAULT_NOTIFY_TEMPLATES

_CHANNEL_KEY_GROUPS: list[tuple[str, str, list[str]]] = [
    ("BARK", "Bark", ["BARK_PUSH"]),
    ("TG_BOT", "Telegram Bot", ["TG_BOT_TOKEN", "TG_USER_ID"]),
    ("DD_BOT", "钉钉机器人", ["DD_BOT_TOKEN"]),
    ("FS", "飞书机器人", ["FSKEY"]),
    ("QYWX_KEY", "企业微信机器人", ["QYWX_KEY"]),
    ("QYWX_AM", "企业微信应用", ["QYWX_AM"]),
    ("PUSH_PLUS", "PushPlus", ["PUSH_PLUS_TOKEN"]),
    ("PUSH_KEY", "Server 酱", ["PUSH_KEY"]),
    ("GOTIFY", "Gotify", ["GOTIFY_URL", "GOTIFY_TOKEN"]),
    ("DEER", "PushDeer", ["DEER_KEY"]),
    ("SMTP", "SMTP 邮件", ["SMTP_SERVER", "SMTP_EMAIL"]),
    ("WEBHOOK", "自定义 Webhook", ["WEBHOOK_URL"]),
]


class NotificationTemplatesUpdateIn(BaseModel):
    quiet_hours_enabled: bool = False
    quiet_start: str = Field(default="23:00", max_length=16)
    quiet_end: str = Field(default="07:00", max_length=16)
    aggregate_window_s: int = Field(default=0, ge=0, le=3600)
    daily_digest_enabled: bool = True
    daily_digest_time: str = Field(default="21:30", max_length=16)
    events: dict[str, dict[str, object]] = Field(default_factory=dict)


@router.get("/channels", dependencies=[Depends(require_permissions(NOTIFY_READ))])
def get_notification_channels(db: Session = Depends(get_db)):
    """F-042 / R2-104: 返回已配置的通知渠道状态摘要（零密钥回显 + 附带 test_id 内部渠道 ID），供多渠道精准测试。"""
    item = get_or_create_notification_setting(db)
    cfg = load_notification_config(item)
    raw_enabled_map = cfg.get("__channel_enabled") if isinstance(cfg.get("__channel_enabled"), dict) else {}
    norm_enabled_map = {
        legacy_notify.normalize_channel_id(k): bool(v)
        for k, v in raw_enabled_map.items()
        if legacy_notify.normalize_channel_id(k)
    }
    channels = []
    for code, label, req_keys in _CHANNEL_KEY_GROUPS:
        test_id = legacy_notify.normalize_channel_id(code)
        configured = all(bool(str(cfg.get(k) or "").strip()) for k in req_keys)
        explicit_flag = norm_enabled_map.get(test_id)
        enabled = bool(configured and (explicit_flag is not False))
        channels.append(
            {
                "code": code,
                "test_id": test_id,
                "event_types": [
                    key for key in legacy_notify.NOTIFY_EVENT_CATEGORIES
                    if legacy_notify.channel_accepts_category(cfg, test_id, key)
                ],
                "label": label,
                "configured": configured,
                "enabled": enabled,
            }
        )
    return {
        "channels": channels,
        "enabled_count": sum(1 for c in channels if c["enabled"]),
        "event_categories": [{"key": k, "label": v} for k, v in legacy_notify.NOTIFY_EVENT_CATEGORIES.items()],
    }


@router.get("/templates", dependencies=[Depends(require_permissions(NOTIFY_READ))])
def get_notification_templates(db: Session = Depends(get_db)):
    """F-042: 获取通知事件矩阵、模板与静默聚合配置。"""
    return load_notify_templates(db)


@router.put("/templates", dependencies=[Depends(require_permissions(NOTIFY_WRITE))])
def put_notification_templates(
    request: Request,
    payload: NotificationTemplatesUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """F-042 / F-093: 保存通知事件矩阵、自定义模板与静默窗口，并对模板中的未知变量返回明确告警。"""
    from app.services.notifications.sender import find_unknown_template_vars

    data = payload.model_dump()
    warnings: list[str] = []
    events = data.get("events") if isinstance(data.get("events"), dict) else {}
    for ev_key, ev_val in events.items():
        if not isinstance(ev_val, dict):
            continue
        for field_name in ("title", "body", "content"):
            tpl_str = str(ev_val.get(field_name) or "")
            unknown_vars = find_unknown_template_vars(tpl_str)
            if unknown_vars:
                warnings.append(f"事件 {ev_key}.{field_name} 包含未知模板变量：{', '.join(unknown_vars)}")
    write_config_raw(db, _NOTIFY_TEMPLATES_KEY, data)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="notify.templates.update",
        target_type="system_config",
        target_id=_NOTIFY_TEMPLATES_KEY,
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    try:
        from app.extensions.runtime.task_scheduler import task_scheduler_manager

        task_scheduler_manager.apply_daily_digest_job(data)
    except Exception as sched_exc:
        logger.debug("热重载每日订阅日报调度跳过: %s", sched_exc)
    return {**data, "warnings": warnings}


@router.post("/templates/reset", dependencies=[Depends(require_permissions(NOTIFY_WRITE))])
def post_reset_notification_templates(
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """v2.41.4: 一键恢复全部事件为最新富文本默认模板（保留夜间免打扰与每日日报开关时间）。"""
    current_cfg = load_notify_templates(db)
    reset_data = json.loads(json.dumps(_DEFAULT_NOTIFY_TEMPLATES, ensure_ascii=False))
    for k in (
        "quiet_hours_enabled",
        "quiet_start",
        "quiet_end",
        "aggregate_window_s",
        "daily_digest_enabled",
        "daily_digest_time",
    ):
        if k in current_cfg:
            reset_data[k] = current_cfg[k]
    write_config_raw(db, _NOTIFY_TEMPLATES_KEY, reset_data)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="notify.templates.reset",
        target_type="system_config",
        target_id=_NOTIFY_TEMPLATES_KEY,
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return reset_data


@router.post("/daily-digest/send", dependencies=[Depends(require_permissions(NOTIFY_WRITE))])
def post_send_daily_subscription_digest(
    request: Request,
    preview_only: bool = Query(False),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """v2.41.4: 手动预览或立即推送今日订阅与入库汇总日报。"""
    from app.services.notifications.daily_digest import (
        build_daily_subscription_digest,
        send_daily_subscription_digest,
    )

    if preview_only:
        title, body, stats = build_daily_subscription_digest(db)
        return {"ok": True, "preview": True, "title": title, "body": body, "stats": stats}
    res = send_daily_subscription_digest(db, trigger="manual", force=True)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="notify.daily_digest.send",
        target_type="notification",
        target_id="daily_subscription_digest",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
        detail=f"sent={res.get('sent', 0)}/{res.get('total_channels', 0)}",
    )
    db.commit()
    return res
