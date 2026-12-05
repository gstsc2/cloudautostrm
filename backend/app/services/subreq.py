"""订阅请求通道服务（求片提交、自动审批、人工审批/拒绝、通道配置管理）。"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import re
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.models.subreq import SubreqChannelState, SubreqRequest
from app.schemas.media_post import MASKED_TOKEN
from app.services.subscription_task_linker import ensure_drama_task_for_media
from app.services.system_settings import get_or_create_system_config

logger = logging.getLogger(__name__)
SUBREQ_SETTINGS_CONFIG_KEY = "subreq_settings"
_SENSITIVE_CFG_TOKENS = ("secret", "token", "password", "api_key", "apikey")


def _is_sensitive_key(key: str) -> bool:
    low = str(key or "").strip().lower()
    return any(tok in low for tok in _SENSITIVE_CFG_TOKENS)


def mask_channel_config_json(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except Exception as _exc:
        logger.debug("handled exception at services/subreq.py:35: %s", _exc)
        return None
    if not isinstance(data, dict):
        return None
    masked = {
        k: (MASKED_TOKEN if (_is_sensitive_key(k) and str(v or "").strip()) else v)
        for k, v in data.items()
    }
    return json.dumps(masked, ensure_ascii=False)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def get_subreq_settings(db: Session) -> dict[str, Any]:
    """读取订阅请求总开关等全局配置（存 system_configs，零迁移，默认开启）。"""
    item = get_or_create_system_config(db, config_key=SUBREQ_SETTINGS_CONFIG_KEY)
    raw = item.config_json
    payload: dict[str, Any] = {}
    if isinstance(raw, dict):
        payload = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                payload = parsed
        except Exception as exc:
            logger.debug("解析 subreq_settings 配置失败，回退默认开启: %s", exc)
            payload = {}
    return {
        "enabled": bool(payload.get("enabled", True)),
    }


def update_subreq_settings(db: Session, *, enabled: bool | None = None) -> dict[str, Any]:
    cfg = get_subreq_settings(db)
    if enabled is not None:
        cfg["enabled"] = bool(enabled)
    item = get_or_create_system_config(db, config_key=SUBREQ_SETTINGS_CONFIG_KEY)
    item.config_json = json.dumps(cfg, ensure_ascii=False)
    db.add(item)
    db.flush()
    return cfg


def get_or_create_channel(db: Session, channel: str) -> SubreqChannelState:
    key = str(channel or "web").strip().lower()[:64]
    row = db.scalars(select(SubreqChannelState).where(SubreqChannelState.channel == key)).first()
    if row is None:
        row = SubreqChannelState(channel=key, enabled=True, auto_approve=False)
        db.add(row)
        db.flush()
    return row


def list_channels(db: Session) -> list[SubreqChannelState]:
    for default_ch in ("web", "telegram", "webhook", "emby"):
        get_or_create_channel(db, default_ch)
    return list(db.scalars(select(SubreqChannelState).order_by(SubreqChannelState.channel.asc())).all())


def update_channel(
    db: Session,
    channel: str,
    *,
    enabled: bool | None = None,
    auto_approve: bool | None = None,
    default_account: str | None = None,
    config: dict[str, Any] | None = None,
) -> SubreqChannelState:
    row = get_or_create_channel(db, channel)
    if enabled is not None:
        row.enabled = bool(enabled)
    if auto_approve is not None:
        row.auto_approve = bool(auto_approve)
    if default_account is not None:
        row.default_account = default_account.strip() or None
    if config is not None:
        existing_cfg: dict[str, Any] = {}
        if row.config_json:
            try:
                parsed = json.loads(row.config_json)
                if isinstance(parsed, dict):
                    existing_cfg = parsed
            except Exception:
                existing_cfg = {}
        merged_cfg: dict[str, Any] = {}
        for k, v in config.items():
            if _is_sensitive_key(k) and str(v or "").strip() == MASKED_TOKEN and k in existing_cfg:
                merged_cfg[k] = existing_cfg[k]
            else:
                merged_cfg[k] = v
        row.config_json = json.dumps(merged_cfg, ensure_ascii=False) if merged_cfg else None
    row.last_active_at = _now()
    db.flush()
    return row


def create_subreq(db: Session, payload: dict[str, Any]) -> SubreqRequest:
    if not get_subreq_settings(db).get("enabled", True):
        raise bad_request("SUBREQ_GLOBAL_DISABLED", "订阅请求总开关已关闭，请先在「设置 → 订阅请求」中开启")
    ch_name = str(payload.get("channel") or "web").strip().lower()[:64]
    ch = get_or_create_channel(db, ch_name)
    ch.last_active_at = _now()

    auto_ok = bool(ch.auto_approve)
    wf_ids = payload.get("workflow_ids")
    row = SubreqRequest(
        channel=ch_name,
        external_user_id=str(payload.get("external_user_id") or "")[:128] or None,
        external_username=str(payload.get("external_username") or "")[:255] or None,
        chat_id=str(payload.get("chat_id") or "")[:128] or None,
        reply_token=str(payload.get("reply_token") or "")[:255] or None,
        media_source=str(payload.get("media_source") or "tmdb")[:32],
        media_type=str(payload.get("media_type") or "movie")[:16],
        tmdb_id=int(payload["tmdb_id"]) if payload.get("tmdb_id") is not None else None,
        title=str(payload.get("title") or "").strip()[:512],
        year=int(payload["year"]) if payload.get("year") is not None else None,
        season=int(payload["season"]) if payload.get("season") is not None else None,
        status="approved" if auto_ok else "pending",
        auto_approved=auto_ok,
        requested_account=(str(payload.get("requested_account") or "").strip() or ch.default_account),
        workflow_ids_json=json.dumps(wf_ids, ensure_ascii=False) if isinstance(wf_ids, list) else None,
        decided_at=_now() if auto_ok else None,
    )
    db.add(row)
    db.flush()
    if auto_ok:
        task, _act = ensure_drama_task_for_media(
            db,
            title=row.title,
            media_type=row.media_type,
            tmdb_id=row.tmdb_id,
            shareurl=payload.get("shareurl") or payload.get("share_url"),
            savepath=payload.get("savepath"),
            account_name=row.requested_account,
            auto_search_share=True,
        )
        if task is not None:
            row.linked_task_id = task.id
            db.flush()
    return row


def approve_subreq(
    db: Session,
    row: SubreqRequest,
    *,
    actor_user_id: int | None = None,
    account: str | None = None,
    shareurl: str | None = None,
    savepath: str | None = None,
    create_task: bool = True,
) -> SubreqRequest:
    row.status = "approved"
    row.decided_by_user_id = actor_user_id
    row.decided_at = _now()
    row.reject_reason = None
    if account and account.strip():
        row.requested_account = account.strip()
    if create_task and not row.linked_task_id:
        task, _act = ensure_drama_task_for_media(
            db,
            title=row.title,
            media_type=row.media_type,
            tmdb_id=row.tmdb_id,
            shareurl=shareurl,
            savepath=savepath,
            account_name=row.requested_account,
            auto_search_share=True,
        )
        if task is not None:
            row.linked_task_id = task.id
    db.flush()
    return row


def parse_inbound_bot_payload(channel: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """兼容解析 Telegram Bot Update、企业微信/钉钉文本消息及通用 Webhook JSON。"""
    if not isinstance(payload, dict):
        return None
    # Telegram Update 格式
    tg_msg = payload.get("message") or payload.get("edited_message")
    if isinstance(tg_msg, dict) and isinstance(tg_msg.get("text"), str):
        raw_text = tg_msg.get("text", "").strip()
        sender = tg_msg.get("from") if isinstance(tg_msg.get("from"), dict) else {}
        chat = tg_msg.get("chat") if isinstance(tg_msg.get("chat"), dict) else {}
        base: dict[str, Any] = {
            "channel": channel,
            "external_user_id": str(sender.get("id") or "") or None,
            "external_username": str(sender.get("username") or sender.get("first_name") or "") or None,
            "chat_id": str(chat.get("id") or "") or None,
            "reply_token": str(tg_msg.get("message_id") or "") or None,
        }
    else:
        raw_text = str(payload.get("title") or payload.get("text") or payload.get("content") or "").strip()
        base = {
            "channel": channel,
            "external_user_id": str(payload.get("external_user_id") or payload.get("user_id") or "") or None,
            "external_username": str(payload.get("external_username") or payload.get("username") or "") or None,
            "chat_id": str(payload.get("chat_id") or "") or None,
            "reply_token": str(payload.get("reply_token") or "") or None,
            "media_type": payload.get("media_type"),
            "tmdb_id": payload.get("tmdb_id"),
            "year": payload.get("year"),
            "season": payload.get("season"),
            "requested_account": payload.get("requested_account"),
            "shareurl": payload.get("shareurl") or payload.get("share_url"),
            "savepath": payload.get("savepath"),
        }

    # 提取文本中内嵌的网盘分享链接
    url_match = re.search(r"https?://\S+", raw_text)
    if url_match and not base.get("shareurl"):
        base["shareurl"] = url_match.group(0).rstrip(".,);]")
        raw_text = (raw_text[: url_match.start()] + " " + raw_text[url_match.end() :]).strip()

    # 剥离常见 Bot 指令前缀：/req /sub /求片 /订阅
    cleaned = re.sub(r"^/(?:req|request|sub|subscribe|求片|订阅)(?:@\S+)?\s*", "", raw_text, flags=re.IGNORECASE).strip()
    if not cleaned:
        return None

    # 识别末尾年份（如 "驯龙高手 2025"）
    if base.get("year") is None:
        ym = re.search(r"(?:^|\s)((?:19|20)\d{2})$", cleaned)
        if ym:
            base["year"] = int(ym.group(1))
            cleaned = cleaned[: ym.start()].strip()

    # 识别季号（如 "S02" / "第2季"）
    if base.get("season") is None:
        sm = re.search(r"(?:\bS0?(\d{1,2})\b|第\s*(\d{1,2})\s*季)", cleaned, flags=re.IGNORECASE)
        if sm:
            base["season"] = int(sm.group(1) or sm.group(2))
            base["media_type"] = base.get("media_type") or "tv"

    base["title"] = cleaned[:512]
    base["media_type"] = str(base.get("media_type") or ("tv" if base.get("season") else "movie"))
    return base


def ingest_subreq_webhook(db: Session, *, channel: str, payload: dict[str, Any]) -> SubreqRequest | None:
    ch = get_or_create_channel(db, channel)
    if not ch.enabled:
        return None
    parsed = parse_inbound_bot_payload(ch.channel, payload)
    if not parsed:
        return None
    return create_subreq(db, parsed)


def reject_subreq(db: Session, row: SubreqRequest, *, actor_user_id: int | None = None, reason: str | None = None) -> SubreqRequest:
    row.status = "rejected"
    row.decided_by_user_id = actor_user_id
    row.decided_at = _now()
    row.reject_reason = (reason or "").strip() or "管理员已拒绝"
    db.flush()
    return row


def list_subreqs(
    db: Session,
    *,
    status: str | None = None,
    channel: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    stmt = select(SubreqRequest)
    if status and status.strip():
        stmt = stmt.where(SubreqRequest.status == status.strip())
    if channel and channel.strip():
        stmt = stmt.where(SubreqRequest.channel == channel.strip())
    total = int(db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0)
    p = max(1, int(page))
    ps = max(1, min(200, int(page_size)))
    rows = list(db.scalars(stmt.order_by(SubreqRequest.id.desc()).offset((p - 1) * ps).limit(ps)).all())
    return {"total": total, "page": p, "page_size": ps, "items": rows}
