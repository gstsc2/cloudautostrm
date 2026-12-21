"""订阅请求通道 API（挂载在 `/api/subreq`）。"""

from __future__ import annotations

import hmac
import json

from fastapi import APIRouter, Depends, Header, Query, Request
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.errors import bad_request, forbidden, not_found
from app.core.net_safety import get_client_ip
from app.core.permissions import SUBREQ_READ, SUBREQ_WRITE
from app.db.session import get_db
from app.models.subreq import SubreqChannelState, SubreqRequest
from app.schemas.subreq import (
    SubreqApproveIn,
    SubreqChannelOut,
    SubreqChannelUpdateIn,
    SubreqCreateIn,
    SubreqListOut,
    SubreqRejectIn,
    SubreqRequestOut,
    SubreqSettingsOut,
    SubreqSettingsUpdateIn,
)
from app.services import audit
from app.services import subreq as subreq_service

router = APIRouter()


def _audit(db: Session, current: CurrentUser, request: Request, *, action: str, target_id: str, target_name: str | None = None) -> None:
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action=action,
        target_type="subreq",
        target_name=target_name,
        target_id=target_id,
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )


@router.get("/requests", response_model=SubreqListOut, dependencies=[Depends(require_permissions(SUBREQ_READ))])
def get_requests(
    status: str | None = None,
    channel: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    data = subreq_service.list_subreqs(db, status=status, channel=channel, page=page, page_size=page_size)
    return SubreqListOut(
        total=data["total"],
        page=data["page"],
        page_size=data["page_size"],
        items=[SubreqRequestOut.model_validate(r) for r in data["items"]],
    )


@router.post("/requests", response_model=SubreqRequestOut, dependencies=[Depends(require_permissions(SUBREQ_WRITE))])
def post_request(
    request: Request,
    payload: SubreqCreateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = subreq_service.create_subreq(db, payload.model_dump())
    _audit(db, current, request, action="subreq.create", target_id=str(row.id), target_name=row.title)
    db.commit()
    db.refresh(row)
    return SubreqRequestOut.model_validate(row)


@router.post("/requests/{req_id:int}/approve", response_model=SubreqRequestOut, dependencies=[Depends(require_permissions(SUBREQ_WRITE))])
def post_approve(
    req_id: int,
    request: Request,
    payload: SubreqApproveIn | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = db.get(SubreqRequest, req_id)
    if row is None:
        raise not_found("SUBREQ_NOT_FOUND", "订阅请求不存在")
    subreq_service.approve_subreq(
        db,
        row,
        actor_user_id=current.user.id,
        season=payload.season if payload else None,
        account=payload.requested_account if payload else None,
        shareurl=payload.shareurl if payload else None,
        savepath=payload.savepath if payload else None,
        create_task=bool(payload.create_task) if payload else True,
    )
    _audit(db, current, request, action="subreq.approve", target_id=str(req_id), target_name=row.title)
    db.commit()
    db.refresh(row)
    return SubreqRequestOut.model_validate(row)


@router.post("/requests/{req_id:int}/reject", response_model=SubreqRequestOut, dependencies=[Depends(require_permissions(SUBREQ_WRITE))])
def post_reject(
    req_id: int,
    request: Request,
    payload: SubreqRejectIn | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = db.get(SubreqRequest, req_id)
    if row is None:
        raise not_found("SUBREQ_NOT_FOUND", "订阅请求不存在")
    subreq_service.reject_subreq(
        db,
        row,
        actor_user_id=current.user.id,
        reason=payload.reason if payload else None,
    )
    _audit(db, current, request, action="subreq.reject", target_id=str(req_id), target_name=row.title)
    db.commit()
    db.refresh(row)
    return SubreqRequestOut.model_validate(row)


@router.delete("/requests/{req_id:int}", dependencies=[Depends(require_permissions(SUBREQ_WRITE))])
def delete_request(
    req_id: int,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = db.get(SubreqRequest, req_id)
    if row is None:
        raise not_found("SUBREQ_NOT_FOUND", "订阅请求不存在")
    db.delete(row)
    _audit(db, current, request, action="subreq.delete", target_id=str(req_id), target_name=row.title)
    db.commit()
    return {"ok": True}


def _channel_out(row) -> SubreqChannelOut:
    return SubreqChannelOut(
        id=row.id,
        channel=row.channel,
        enabled=bool(row.enabled),
        auto_approve=bool(row.auto_approve),
        default_account=row.default_account,
        config_json=subreq_service.mask_channel_config_json(row.config_json),
        last_active_at=row.last_active_at,
        updated_at=row.updated_at,
    )


@router.get("/settings", response_model=SubreqSettingsOut, dependencies=[Depends(require_permissions(SUBREQ_READ))])
def get_settings_route(db: Session = Depends(get_db), current: CurrentUser = Depends(get_current_user)):
    cfg = subreq_service.get_subreq_settings(db)
    db.commit()
    return SubreqSettingsOut(**cfg)


@router.put("/settings", response_model=SubreqSettingsOut, dependencies=[Depends(require_permissions(SUBREQ_WRITE))])
def put_settings_route(
    request: Request,
    payload: SubreqSettingsUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    cfg = subreq_service.update_subreq_settings(db, enabled=payload.enabled)
    _audit(db, current, request, action="subreq.settings.update", target_id="global")
    db.commit()
    return SubreqSettingsOut(**cfg)


@router.get("/channels", response_model=list[SubreqChannelOut], dependencies=[Depends(require_permissions(SUBREQ_READ))])
def get_channels(db: Session = Depends(get_db), current: CurrentUser = Depends(get_current_user)):
    rows = subreq_service.list_channels(db)
    db.commit()
    return [_channel_out(r) for r in rows]


@router.put("/channels/{channel}", response_model=SubreqChannelOut, dependencies=[Depends(require_permissions(SUBREQ_WRITE))])
def put_channel(
    channel: str,
    request: Request,
    payload: SubreqChannelUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = subreq_service.update_channel(
        db,
        channel,
        enabled=payload.enabled,
        auto_approve=payload.auto_approve,
        default_account=payload.default_account,
        config=payload.config,
    )
    _audit(db, current, request, action="subreq.channel.update", target_id=channel)
    db.commit()
    db.refresh(row)
    return _channel_out(row)


@router.post("/webhook/{channel}")
def subreq_inbound_webhook(
    channel: str,
    payload: dict,
    secret: str | None = Query(default=None),
    x_subreq_secret: str | None = Header(default=None, alias="X-Subreq-Secret"),
    db: Session = Depends(get_db),
):
    """外部 Bot / Webhook 入站求片接口（支持 Telegram Bot Update、企微/钉钉文本与通用 JSON）。

    安全校验：通道 `config_json` 中需配置 `webhook_secret`，请求通过 `X-Subreq-Secret` 头或 `?secret=` 校验。
    """
    if not subreq_service.get_subreq_settings(db).get("enabled", True):
        raise bad_request("SUBREQ_GLOBAL_DISABLED", "订阅请求总开关已关闭")
    ch_key = str(channel or "").strip().lower()
    ch = subreq_service.get_subreq_channel_by_key(db, ch_key)
    if ch is None:
        raise forbidden("SUBREQ_WEBHOOK_FORBIDDEN", "Webhook 密钥未配置或不匹配")
    cfg = {}
    if ch.config_json:
        try:
            cfg = json.loads(ch.config_json)
        except Exception:
            cfg = {}
    expected_secret = str((cfg or {}).get("webhook_secret") or "").strip()
    provided_secret = str(x_subreq_secret or secret or payload.get("secret") or "").strip()
    if not expected_secret or not hmac.compare_digest(provided_secret, expected_secret):
        raise forbidden("SUBREQ_WEBHOOK_FORBIDDEN", "Webhook 密钥未配置或不匹配")
    if not ch.enabled:
        raise bad_request("SUBREQ_CHANNEL_DISABLED", f"通道 {ch.channel} 未启用")

    row = subreq_service.ingest_subreq_webhook(db, channel=ch.channel, payload=payload)
    if row is None:
        db.commit()
        return {"ok": True, "ignored": True, "request": None}
    db.commit()
    db.refresh(row)
    return {"ok": True, "ignored": False, "request": SubreqRequestOut.model_validate(row).model_dump(mode="json")}
