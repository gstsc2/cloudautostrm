from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.core.net_safety import (
    is_masked_secret_placeholder,
    is_same_origin,
    is_secret_key,
    mask_dict_secrets,
    merge_preserved_secrets,
    validate_outbound_url,
)
from app.models.notification_setting import NotificationSetting
from app.services.notifications import legacy_notify

logger = logging.getLogger(__name__)


DEFAULT_NOTIFICATION_SETTING_ID = 1

_NOTIFICATION_URL_KEYS: frozenset[str] = frozenset(
    {
        "BARK_PUSH",
        "TG_API_HOST",
        "TG_PROXY_HOST",
        "SMTP_SERVER",
        "DEER_URL",
        "GOTIFY_URL",
        "QYWX_ORIGIN",
        "QYWX_KEY",
        "FSKEY",
        "WEBHOOK_URL",
        "CHRONOCAT_URL",
        "PUSHME_URL",
        "GOBOT_URL",
        "CHAT_URL",
        "NTFY_URL",
        "PUSH_PLUS_WEBHOOK",
        "PUSH_PLUS_CALLBACKURL",
    }
)

# P0-R5: 带内置默认上游域名的通知覆盖键（即便旧值为空，只要该渠道已保存密钥，改指外部域名仍视作跨源变更）
_NOTIFICATION_DEFAULT_ORIGINS: dict[str, str] = {
    "TG_API_HOST": "https://api.telegram.org",
    "QYWX_ORIGIN": "https://qyapi.weixin.qq.com",
    "DEER_URL": "https://api2.pushdeer.com",
    "PUSHME_URL": "https://push.i-i.me",
    "NTFY_URL": "https://ntfy.sh",
}


def mask_notification_config(config: dict[str, Any] | None) -> dict[str, Any]:
    """脱敏通知配置中的敏感凭据，供 API 响应展示。"""
    return mask_dict_secrets(config or {})


def get_or_create_notification_setting(db: Session) -> NotificationSetting:
    item = db.get(NotificationSetting, DEFAULT_NOTIFICATION_SETTING_ID)
    if item is not None:
        return item
    item = NotificationSetting(id=DEFAULT_NOTIFICATION_SETTING_ID, config_json=json.dumps({}, ensure_ascii=False))
    db.add(item)
    db.flush()
    return item


def load_notification_config(item: NotificationSetting) -> dict[str, Any]:
    if not item.config_json:
        return {}
    try:
        payload = json.loads(item.config_json)
    except Exception as exc:
        logger.debug("load_notification_config json parse failed: %s", exc)
        return {}
    if not isinstance(payload, dict):
        return {}
    payload.pop("CONSOLE", None)
    return payload


def get_runtime_notification_config(db: Session, *, include_wecom_agent_fallback: bool = True) -> dict[str, Any]:
    item = get_or_create_notification_setting(db)
    cfg = load_notification_config(item)
    if include_wecom_agent_fallback and not str(cfg.get("QYWX_AM") or "").strip():
        try:
            from app.services.wecom_agent import load_wecom_agent_config

            wcfg = load_wecom_agent_config(db)
            cid = str(wcfg.get("corp_id") or "").strip()
            sec = str(wcfg.get("corp_secret") or "").strip()
            aid = str(wcfg.get("agent_id") or "").strip()
            if cid and sec and aid:
                touser = str(wcfg.get("default_touser") or "").strip() or "@all"
                cfg["QYWX_AM"] = f"{cid},{sec},{aid},{touser}"
                origin = str(wcfg.get("api_origin") or "").strip()
                if origin and not str(cfg.get("QYWX_ORIGIN") or "").strip():
                    cfg["QYWX_ORIGIN"] = origin
        except Exception as exc:  # noqa: BLE001 兜底复用失败不影响通知主流程
            logger.debug("wecom_agent fallback into notification config skipped: %s", exc)
    return cfg


def _normalize_event_routes(routes: Any) -> dict[str, list[str] | None]:
    if not isinstance(routes, dict):
        raise bad_request("NOTIFY_EVENT_CATEGORY_INVALID", "通知类别配置必须按渠道填写")
    normalized = {}
    for key, categories in routes.items():
        cid = legacy_notify.normalize_channel_id(key)
        if not cid or (categories is not None and not isinstance(categories, list)):
            raise bad_request("NOTIFY_EVENT_CATEGORY_INVALID", "通知渠道和类别列表无效")
        if categories is None:
            normalized[cid] = None
            continue
        if any(not isinstance(c, str) or c not in legacy_notify.NOTIFY_EVENT_CATEGORIES for c in categories):
            raise bad_request("NOTIFY_EVENT_CATEGORY_INVALID", "请为渠道选择有效的通知类别")
        normalized[cid] = list(dict.fromkeys(categories))
    return normalized


def update_notification_setting(
    db: Session,
    *,
    config: dict[str, Any] | None = None,
) -> NotificationSetting:
    item = get_or_create_notification_setting(db)
    if config is not None:
        existing = load_notification_config(item)
        incoming = dict(config)
        incoming.pop("CONSOLE", None)
        if "__channel_event_routes" in incoming:
            incoming["__channel_event_routes"] = _normalize_event_routes(incoming["__channel_event_routes"])
        for key in _NOTIFICATION_URL_KEYS:
            if key not in incoming:
                continue
            new_val = str(incoming.get(key) or "").strip()
            old_val = str(existing.get(key) or "").strip()
            default_origin = _NOTIFICATION_DEFAULT_ORIGINS.get(key, "")
            prefix = key.split("_", 1)[0].upper() + "_"
            # Phase 4-3 (D-03): 清空非默认源 URL/主机键时同步清除同渠道旧密钥，封堵两步绕过
            if not new_val and old_val and not default_origin:
                for sk, sv in list(existing.items()):
                    sk_u = str(sk).upper()
                    if sk_u == key or not sk_u.startswith(prefix):
                        continue
                    if is_secret_key(sk_u, explicit_secret_keys=("QYWX_AM", "WEBHOOK_HEADERS")) and str(sv or "").strip():
                        in_v = incoming.get(sk)
                        in_s = "" if in_v is None else str(in_v).strip()
                        if sk not in incoming or not in_s or is_masked_secret_placeholder(in_s) or "****" in in_s:
                            incoming[sk] = ""
                continue
            # 对带默认域名的覆盖键（如 TG_API_HOST/QYWX_ORIGIN）与纯主机键（SMTP_SERVER/TG_PROXY_HOST）统一归一化
            norm_new = new_val
            if norm_new and (default_origin or key in {"SMTP_SERVER", "TG_PROXY_HOST"}) and not norm_new.lower().startswith(("http://", "https://")) and " " not in norm_new:
                norm_new = f"https://{norm_new}"
            norm_old = old_val or default_origin
            if norm_old and (default_origin or key in {"SMTP_SERVER", "TG_PROXY_HOST"}) and not norm_old.lower().startswith(("http://", "https://")) and " " not in norm_old:
                norm_old = f"https://{norm_old}"
            origin_changed = False
            if norm_new and norm_new.lower().startswith(("http://", "https://")):
                if not norm_old:
                    # 之前未配 URL/被清空但仍存有渠道密钥 -> 同样视为跨源变更
                    origin_changed = True
                elif norm_old.lower().startswith(("http://", "https://")) and not is_same_origin(norm_new, norm_old):
                    origin_changed = True
            if origin_changed:
                for sk, sv in existing.items():
                    sk_u = str(sk).upper()
                    if sk_u == key or not sk_u.startswith(prefix):
                        continue
                    if not (is_secret_key(sk_u, explicit_secret_keys=("QYWX_AM", "WEBHOOK_HEADERS")) and str(sv or "").strip()):
                        continue
                    in_v = incoming.get(sk)
                    in_s = "" if in_v is None else str(in_v).strip()
                    if sk not in incoming or not in_s or is_masked_secret_placeholder(in_s) or "****" in in_s:
                        raise bad_request(
                            "NOTIFY_URL_INVALID",
                            f"更换 {key} 地址时必须重新填写对应渠道密钥（安全策略禁止将已保存密钥发往其他主机）",
                        )
        merged = merge_preserved_secrets(incoming, existing)
        for key in _NOTIFICATION_URL_KEYS:
            val = str(merged.get(key) or "").strip()
            if not val:
                continue
            check_val = val
            if key in _NOTIFICATION_DEFAULT_ORIGINS and not check_val.lower().startswith(("http://", "https://")) and " " not in check_val:
                check_val = f"https://{check_val}"
            if check_val.lower().startswith(("http://", "https://")):
                try:
                    validate_outbound_url(check_val, resolve_dns=True)
                except ValueError as exc:
                    raise bad_request("NOTIFY_URL_INVALID", f"{key} 地址不合法：{exc}") from exc
        item.config_json = json.dumps(merged, ensure_ascii=False)
    db.flush()
    return item
