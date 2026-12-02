from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.core.net_safety import mask_dict_secrets, merge_preserved_secrets, validate_outbound_url
from app.models.notification_setting import NotificationSetting

logger = logging.getLogger(__name__)


DEFAULT_NOTIFICATION_SETTING_ID = 1

_NOTIFICATION_URL_KEYS: frozenset[str] = frozenset(
    {
        "BARK_PUSH",
        "TG_API_HOST",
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
        merged = merge_preserved_secrets(incoming, existing)
        for key in _NOTIFICATION_URL_KEYS:
            val = str(merged.get(key) or "").strip()
            if val and val.lower().startswith(("http://", "https://")):
                try:
                    validate_outbound_url(val, resolve_dns=True)
                except ValueError as exc:
                    raise bad_request("NOTIFY_URL_INVALID", f"{key} 地址不合法：{exc}") from exc
        item.config_json = json.dumps(merged, ensure_ascii=False)
    db.flush()
    return item
