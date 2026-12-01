"""v2.26.0 / B 方案：Emby webhook 接收端点（公开路由，靠 URL 里的 token 鉴权）。

Emby「Webhooks」插件配置里填：
    http://<宿主机IP>:5115/api/inbound/emby/<你在设置页生成的 token>

注意：
- 本端点**不做用户登录校验**（Emby 无法带 Bearer），只用 URL token 做 constant-time 比对；
- 永远返回 200（除 token 不匹配给 403），避免 Emby 反复重投同一事件；
- 真正的删除判定在 `services/emby_webhook.handle_emby_event()` 里（含「`.strm` 仍在才算用户主动删」判据）。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.services.emby_webhook import handle_emby_event
from app.services.wecom_agent import handle_wecom_callback_post, verify_wecom_callback_url

router = APIRouter()


@router.post("/emby/{token}")
async def emby_inbound(token: str, request: Request, db: Session = Depends(get_db)):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {"Event": "", "Item": {}}
    result = handle_emby_event(db, payload, token=token)
    if result.get("action") == "rejected":
        return JSONResponse(status_code=403, content=result)
    return result


@router.get("/wecom")
def wecom_inbound_verify(
    msg_signature: str = Query(default=""),
    timestamp: str = Query(default=""),
    nonce: str = Query(default=""),
    echostr: str = Query(default=""),
    db: Session = Depends(get_db),
):
    """v2.37.13: 企业微信自建应用回调 URL 有效性校验（SHA1 验签 + AES-256-CBC 解密 echostr）。"""
    try:
        plain = verify_wecom_callback_url(
            db,
            msg_signature=msg_signature,
            timestamp=timestamp,
            nonce=nonce,
            echostr=echostr,
        )
        return PlainTextResponse(content=plain, status_code=200)
    except PermissionError as exc:
        return PlainTextResponse(content=str(exc), status_code=403)
    except Exception as exc:
        return PlainTextResponse(content=str(exc), status_code=400)


@router.post("/wecom")
async def wecom_inbound_message(
    request: Request,
    msg_signature: str = Query(default=""),
    timestamp: str = Query(default=""),
    nonce: str = Query(default=""),
    db: Session = Depends(get_db),
):
    """v2.37.13: 企业微信加密消息接收回调（验签解密 → 异步调用 AI 智能体回推，5 秒内立即返 success）。"""
    raw_body = (await request.body()).decode("utf-8", errors="ignore")
    try:
        handle_wecom_callback_post(
            db,
            msg_signature=msg_signature,
            timestamp=timestamp,
            nonce=nonce,
            body_xml=raw_body,
        )
        return PlainTextResponse(content="success", status_code=200)
    except PermissionError as exc:
        return PlainTextResponse(content=str(exc), status_code=403)
    except Exception as exc:
        return PlainTextResponse(content=str(exc), status_code=400)


__all__ = ["router"]
