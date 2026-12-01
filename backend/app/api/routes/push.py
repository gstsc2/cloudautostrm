"""T9: Web Push 订阅与测试推送 REST API（挂载于 `/api/push`）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.permissions import NOTIFY_READ, NOTIFY_WRITE
from app.db.session import get_db
from app.services import webpush as service

router = APIRouter()


class PushKeysIn(BaseModel):
    p256dh: str = Field(min_length=1, max_length=255)
    auth: str = Field(min_length=1, max_length=128)


class PushSubscribeIn(BaseModel):
    endpoint: str = Field(min_length=8, max_length=512)
    keys: PushKeysIn | None = None
    p256dh: str | None = Field(default=None, max_length=255)
    auth: str | None = Field(default=None, max_length=128)
    ua: str | None = Field(default=None, max_length=512)


class PushUnsubscribeIn(BaseModel):
    endpoint: str = Field(min_length=1, max_length=512)


class PushTestIn(BaseModel):
    title: str = Field(default="cloudautostrm 浏览器推送测试", max_length=120)
    body: str = Field(default="这是一条来自 cloudautostrm 的 Web Push 测试通知，点击可回到应用。", max_length=400)
    url: str = Field(default="/", max_length=256)


@router.get("/vapid-public-key", dependencies=[Depends(require_permissions(NOTIFY_READ))])
def get_vapid_public_key_api(
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
) -> dict[str, Any]:
    """T9: 返回 VAPID 公钥（Base64URL），首次访问自动生成并持久化密钥对。"""
    pub = service.get_vapid_public_key(db)
    db.commit()
    return {"public_key": pub}


@router.get("/subscriptions", dependencies=[Depends(require_permissions(NOTIFY_READ))])
def get_push_subscriptions_api(
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
) -> dict[str, Any]:
    """查询当前已登记的浏览器推送订阅列表。"""
    rows = service.list_push_subscriptions(db)
    return {
        "total": len(rows),
        "enabled_count": sum(1 for r in rows if r.enabled),
        "items": [
            {
                "id": int(r.id),
                "endpoint_preview": (r.endpoint[:48] + "..." + r.endpoint[-16:]) if len(r.endpoint) > 72 else r.endpoint,
                "ua": r.ua,
                "enabled": bool(r.enabled),
                "fail_count": int(r.fail_count or 0),
                "created_at": r.created_at,
                "last_ok_at": r.last_ok_at,
            }
            for r in rows
        ],
    }


@router.post("/subscribe", dependencies=[Depends(require_permissions(NOTIFY_WRITE))])
def post_push_subscribe(
    request: Request,
    payload: PushSubscribeIn,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
) -> dict[str, Any]:
    """T9: 登记或更新浏览器 Web Push 订阅。"""
    p256dh = payload.keys.p256dh if payload.keys else (payload.p256dh or "")
    auth = payload.keys.auth if payload.keys else (payload.auth or "")
    ua = payload.ua or request.headers.get("user-agent")
    row = service.subscribe_push(db, endpoint=payload.endpoint, p256dh=p256dh, auth=auth, ua=ua)
    db.commit()
    db.refresh(row)
    return {"ok": True, "id": int(row.id), "enabled": bool(row.enabled)}


@router.post("/unsubscribe", dependencies=[Depends(require_permissions(NOTIFY_WRITE))])
def post_push_unsubscribe(
    payload: PushUnsubscribeIn,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
) -> dict[str, Any]:
    """T9: 退订指定浏览器 endpoint。"""
    changed = service.unsubscribe_push(db, endpoint=payload.endpoint)
    db.commit()
    return {"ok": True, "unsubscribed": changed}


@router.post("/test", dependencies=[Depends(require_permissions(NOTIFY_WRITE))])
def post_push_test(
    payload: PushTestIn | None = Body(default=None),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
) -> dict[str, Any]:
    """T9 / R2-116: 向全部已启用订阅发送一条测试浏览器通知；无订阅时返回 ok=False 与中文引导。"""
    body = payload or PushTestIn()
    res = service.send_webpush_to_all(db, body.title, body.body, url=body.url)
    db.commit()
    if int(res.get("total") or 0) == 0:
        return {
            "channel": "webpush",
            "ok": False,
            "total": 0,
            "sent": 0,
            "failed": 0,
            "disabled": 0,
            "message": "当前没有已订阅的浏览器（Web Push）：请在支持通知的浏览器打开本站并点『开启通知』",
        }
    return res
