"""AI Agent 工具组 5：通知推送渠道与企业微信双向智能体配置及连通性测试（6 个工具）。"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.orm import Session

from app.core.deps import CurrentUser
from app.core.permissions import NOTIFY_READ, NOTIFY_WRITE, TASK_READ, TASK_WRITE
from app.services.ai_agent.tool_groups.common import AgentToolSpec

logger = logging.getLogger(__name__)


def _tool_get_notification_config(db: Session, _current: CurrentUser, _args: dict[str, Any]) -> dict[str, Any]:
    from app.services.notifications.settings import get_runtime_notification_config, mask_notification_config

    raw = get_runtime_notification_config(db)
    masked = mask_notification_config(raw)
    channel_enabled = raw.get("__channel_enabled") if isinstance(raw.get("__channel_enabled"), dict) else {}
    event_enabled = raw.get("__event_enabled") if isinstance(raw.get("__event_enabled"), dict) else {}
    configured_keys = [
        k for k, v in raw.items()
        if not str(k).startswith("__") and str(v or "").strip()
    ]
    return {
        "ok": True,
        "configured_keys": sorted(configured_keys),
        "channel_enabled": channel_enabled,
        "event_enabled": event_enabled,
        "config_masked": masked,
    }

def _tool_update_notification_config(db: Session, current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.extensions.runtime.telegram_bot_manager import telegram_bot_manager
    from app.services import audit
    from app.services.notifications.settings import (
        get_runtime_notification_config,
        mask_notification_config,
        update_notification_setting,
    )

    existing = get_runtime_notification_config(db)
    merged = dict(existing)
    updates = args.get("updates")
    changed_keys: list[str] = []
    if isinstance(updates, dict):
        for k, v in updates.items():
            key_name = str(k or "").strip()
            if not key_name or key_name.startswith("__"):
                continue
            merged[key_name] = "" if v is None else str(v).strip()
            changed_keys.append(key_name)

    ch_map = args.get("channel_enabled")
    if isinstance(ch_map, dict):
        cur_ch = dict(merged.get("__channel_enabled") or {}) if isinstance(merged.get("__channel_enabled"), dict) else {}
        for ck, cv in ch_map.items():
            ck_clean = str(ck or "").strip()
            if ck_clean:
                cur_ch[ck_clean] = bool(cv)
                changed_keys.append(f"channel:{ck_clean}")
        merged["__channel_enabled"] = cur_ch

    ev_map = args.get("event_enabled")
    if isinstance(ev_map, dict):
        cur_ev = dict(merged.get("__event_enabled") or {}) if isinstance(merged.get("__event_enabled"), dict) else {}
        for ek, ev in ev_map.items():
            ek_clean = str(ek or "").strip()
            if ek_clean:
                cur_ev[ek_clean] = bool(ev)
                changed_keys.append(f"event:{ek_clean}")
        merged["__event_enabled"] = cur_ev

    if not changed_keys:
        return {"ok": False, "error": "未提供任何要更新的通知配置项（请传 updates / channel_enabled / event_enabled）"}

    update_notification_setting(db, config=merged)
    audit.write_audit_log(
        db,
        actor_user_id=int(current.user.id),
        action="ai_agent.notifications.update",
        target_type="notification_settings",
        target_id="default",
        success=True,
        detail=f"keys={','.join(sorted(set(changed_keys)))[:240]}",
    )
    db.commit()

    if any(k.startswith("TG_") or k == "channel:telegram" for k in changed_keys):
        try:
            telegram_bot_manager.reload()
        except Exception as exc:
            logger.debug("ai_agent reload telegram_bot_manager skipped: %s", exc)

    fresh = get_runtime_notification_config(db)
    return {
        "ok": True,
        "updated_keys": sorted(set(changed_keys)),
        "config_masked": mask_notification_config(fresh),
        "message": f"已更新通知配置（{len(set(changed_keys))} 项），敏感密钥已自动脱敏保护。",
    }

def _tool_test_notification_channel(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.core.outbound import load_outbound_proxy_config
    from app.services.notifications.sender import send_test
    from app.services.notifications.settings import get_runtime_notification_config

    load_outbound_proxy_config(db)
    cfg = get_runtime_notification_config(db)
    raw_channels = args.get("channels")
    channels: list[str] | None = None
    if isinstance(raw_channels, list):
        cleaned = [str(x or "").strip() for x in raw_channels if str(x or "").strip()]
        channels = cleaned or None
    elif isinstance(raw_channels, str) and raw_channels.strip():
        channels = [x.strip() for x in raw_channels.split(",") if x.strip()] or None
    title = str(args.get("title") or "cloudautostrm AI 智能体通知测试").strip()[:120]
    content = str(args.get("content") or "这是一条由 cloudautostrm AI 智能体发出的通知渠道连通性测试消息。").strip()[:500]
    results = send_test(title, content, config=cfg, channels=channels)
    ok_cnt = sum(1 for r in results if isinstance(r, dict) and r.get("ok"))
    return {
        "ok": ok_cnt > 0,
        "sent_count": len(results),
        "success_count": ok_cnt,
        "results": results,
    }

def _tool_get_wecom_agent_config(db: Session, _current: CurrentUser, _args: dict[str, Any]) -> dict[str, Any]:
    from app.services import wecom_agent

    cfg = wecom_agent.load_wecom_agent_config(db)
    return {"ok": True, "config": wecom_agent.mask_wecom_agent_config(cfg)}

def _tool_update_wecom_agent_config(db: Session, current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services import audit, wecom_agent

    allowed_fields = (
        "enabled",
        "corp_id",
        "agent_id",
        "corp_secret",
        "token",
        "encoding_aes_key",
        "api_origin",
        "allowed_users",
        "allow_all_users",
        "default_touser",
        "auto_save_links",
    )
    payload = {k: args[k] for k in allowed_fields if k in args and args[k] is not None}
    if not payload:
        return {"ok": False, "error": "未提供任何企业微信双向智能体配置字段"}
    saved = wecom_agent.save_wecom_agent_config(db, payload)
    audit.write_audit_log(
        db,
        actor_user_id=int(current.user.id),
        action="ai_agent.wecom.update",
        target_type="wecom_agent_config",
        target_id="wecom_agent_config",
        success=True,
        detail=f"fields={','.join(sorted(payload.keys()))[:240]}",
    )
    db.commit()
    return {
        "ok": True,
        "updated_fields": sorted(payload.keys()),
        "config": wecom_agent.mask_wecom_agent_config(saved),
        "message": "已保存企业微信双向智能体配置（Secret/Token/EncodingAESKey 已加密存储），请确认企微后台回调地址为 https://<你的公网域名>/api/inbound/wecom。",
    }

def _tool_test_wecom_agent_connection(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services import wecom_agent

    to_user = str(args.get("to_user") or "").strip() or None
    return wecom_agent.test_wecom_agent_send(db, to_user=to_user)

def _summarize_notify_update(args: dict[str, Any]) -> tuple[str, str]:
    keys: list[str] = []
    if isinstance(args.get("updates"), dict):
        keys.extend(str(k) for k in args["updates"].keys())
    if isinstance(args.get("channel_enabled"), dict):
        keys.extend(f"启停:{k}={bool(v)}" for k, v in args["channel_enabled"].items())
    if isinstance(args.get("event_enabled"), dict):
        keys.extend(f"事件:{k}={bool(v)}" for k, v in args["event_enabled"].items())
    preview = "、".join(keys[:12]) if keys else "（空）"
    return "更新通知渠道配置", f"将更新以下通知配置项（敏感密钥已脱敏不展示）：{preview}"

def _summarize_wecom_update(args: dict[str, Any]) -> tuple[str, str]:
    secret_keys = {"corp_secret", "token", "encoding_aes_key"}
    parts: list[str] = []
    for k, v in (args or {}).items():
        if v is None:
            continue
        if k in secret_keys:
            parts.append(f"{k}=***")
        else:
            parts.append(f"{k}={v}")
    return "更新企业微信双向智能体配置", f"将保存以下字段（密钥已脱敏）：{', '.join(parts[:12])}"


def build_tool_specs() -> list[AgentToolSpec]:
    return [
                AgentToolSpec(
                    name="get_notification_config",
                    category="notify_im",
                    category_label="通知与 IM 渠道",
                    label="查看通知渠道配置",
                    description="只读查看已配置的通知推送渠道（企微机器人/企微应用/飞书/Telegram/Bark/SMTP 等）、启用状态与脱敏摘要，绝不返回明文密钥。",
                    default_risk="read",
                    required_permission=NOTIFY_READ,
                    parameters={"type": "object", "properties": {}},
                    handler=_tool_get_notification_config,
                ),
                AgentToolSpec(
                    name="update_notification_config",
                    category="notify_im",
                    category_label="通知与 IM 渠道",
                    label="更新通知渠道配置",
                    description="更新推送通知配置项（如 QYWX_KEY 企微机器人支持裸 UUID 或完整 URL、QYWX_AM 企微应用 corpid,corpsecret,agentid,touser、QYWX_ORIGIN、FSKEY 飞书、TG_BOT_TOKEN、TG_USER_ID、BARK_PUSH）以及渠道/事件开关。自动执行 SSRF 校验并脱敏审计。",
                    default_risk="high",
                    required_permission=NOTIFY_WRITE,
                    parameters={
                        "type": "object",
                        "properties": {
                            "updates": {
                                "type": "object",
                                "description": "要更新的通知配置键值对，如 {\"QYWX_KEY\": \"...\", \"QYWX_AM\": \"corpid,secret,agentid,touser\", \"FSKEY\": \"...\"}；设为空字符串可清空",
                            },
                            "channel_enabled": {
                                "type": "object",
                                "description": "渠道启停开关映射，如 {\"wecom_bot\": true, \"wecom_app\": true, \"feishu\": false, \"telegram\": true}",
                            },
                            "event_enabled": {
                                "type": "object",
                                "description": "通知事件开关映射，如 {\"transfer_success\": true, \"drama_update\": true}",
                            },
                        },
                    },
                    handler=_tool_update_notification_config,
                    summary_builder=_summarize_notify_update,
                ),
                AgentToolSpec(
                    name="test_notification_channel",
                    category="notify_im",
                    category_label="通知与 IM 渠道",
                    label="测试通知渠道推送",
                    description="向指定或全部已配置通知渠道发送一条测试消息并验证连通性（支持 channels 如 [\"wecom_bot\"] / [\"wecom_app\"] / [\"feishu\"] / [\"telegram\"] / [\"bark\"]）。",
                    default_risk="medium",
                    required_permission=NOTIFY_WRITE,
                    parameters={
                        "type": "object",
                        "properties": {
                            "channels": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "指定测试渠道列表（留空则测试全部已配置渠道），如 [\"wecom_bot\"]、[\"wecom_app\"]、[\"feishu\"]",
                            },
                            "title": {"type": "string", "description": "可选测试标题"},
                            "content": {"type": "string", "description": "可选测试内容"},
                        },
                    },
                    handler=_tool_test_notification_channel,
                ),
                AgentToolSpec(
                    name="get_wecom_agent_config",
                    category="notify_im",
                    category_label="通知与 IM 渠道",
                    label="查看企业微信双向智能体配置",
                    description="只读查看企业微信自建应用双向 AI 对话配置（含回调路径 /api/inbound/wecom、CorpID、AgentId、白名单与密钥配置状态，敏感字段已脱敏）。",
                    default_risk="read",
                    required_permission=TASK_READ,
                    parameters={"type": "object", "properties": {}},
                    handler=_tool_get_wecom_agent_config,
                ),
                AgentToolSpec(
                    name="update_wecom_agent_config",
                    category="notify_im",
                    category_label="通知与 IM 渠道",
                    label="配置企业微信双向智能体",
                    description="保存企业微信自建应用双向回调配置（启用开关、CorpID、AgentId、Secret、Token、43位 EncodingAESKey、允许对话的 UserID 白名单 allowed_users、默认接收人 default_touser、自动转存链接开关 auto_save_links）。敏感凭据自动 Fernet 加密存储。",
                    default_risk="high",
                    required_permission=TASK_WRITE,
                    parameters={
                        "type": "object",
                        "properties": {
                            "enabled": {"type": "boolean", "description": "是否启用企业微信双向 AI 智能体"},
                            "corp_id": {"type": "string", "description": "企业微信 CorpID"},
                            "agent_id": {"type": "string", "description": "自建应用 AgentId"},
                            "corp_secret": {"type": "string", "description": "自建应用 Secret（留空不传保持不变）"},
                            "token": {"type": "string", "description": "接收消息服务器 Token"},
                            "encoding_aes_key": {"type": "string", "description": "43 位 EncodingAESKey"},
                            "api_origin": {"type": "string", "description": "可选企业微信 API 反代地址，默认 https://qyapi.weixin.qq.com"},
                            "allowed_users": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "允许对话的企微 UserID 白名单（留空默认拒绝，强烈建议填写）",
                            },
                            "allow_all_users": {"type": "boolean", "description": "白名单为空时是否放行全部成员（默认 false，不推荐）"},
                            "default_touser": {"type": "string", "description": "默认测试接收人 UserID"},
                            "auto_save_links": {"type": "boolean", "description": "收到网盘分享或磁力链接时是否自动转存"},
                        },
                    },
                    handler=_tool_update_wecom_agent_config,
                    summary_builder=_summarize_wecom_update,
                ),
                AgentToolSpec(
                    name="test_wecom_agent_connection",
                    category="notify_im",
                    category_label="通知与 IM 渠道",
                    label="测试企业微信智能体发送",
                    description="使用当前已保存的企业微信双向智能体配置向指定 UserID（或默认接收人）发送一条连通性测试消息。",
                    default_risk="medium",
                    required_permission=NOTIFY_WRITE,
                    parameters={
                        "type": "object",
                        "properties": {
                            "to_user": {"type": "string", "description": "可选测试接收人企微 UserID，留空使用 default_touser"},
                        },
                    },
                    handler=_tool_test_wecom_agent_connection,
                ),
    ]
