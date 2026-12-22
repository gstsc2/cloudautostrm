"""F-055: 出站代理配置与出口探测接口。"""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core import outbound
from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.errors import bad_request
from app.core.net_safety import get_client_ip
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.services import audit, operation_logs

router = APIRouter()


class OutboundProxyUpdateIn(BaseModel):
    enabled: bool | None = None
    url: str | None = Field(default=None, max_length=512)
    username: str | None = Field(default=None, max_length=128)
    password: str | None = Field(default=None, max_length=256)
    scope: list[str] | None = None
    no_proxy: list[str] | None = None
    timeout_s: float | None = Field(default=None, ge=2.0, le=60.0)


class OutboundProxyTestIn(BaseModel):
    enabled: bool | None = None
    url: str | None = Field(default=None, max_length=512)
    username: str | None = Field(default=None, max_length=128)
    password: str | None = Field(default=None, max_length=256)
    timeout_s: float | None = Field(default=None, ge=2.0, le=30.0)
    test_url: str | None = Field(default=None, max_length=512)


@router.get("/proxy", dependencies=[Depends(require_permissions(TASK_READ))])
def get_outbound_proxy(db: Session = Depends(get_db)):
    cfg = outbound.load_outbound_proxy_config(db)
    return outbound.mask_outbound_proxy_config(cfg)


@router.put("/proxy", dependencies=[Depends(require_permissions(TASK_WRITE))])
def put_outbound_proxy(
    request: Request,
    payload: OutboundProxyUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        saved = outbound.save_outbound_proxy_config(db, payload.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise bad_request("OUTBOUND_PROXY_INVALID", str(exc)) from exc

    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="outbound.proxy.update",
        target_type="system_config",
        target_id="outbound_proxy",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"enabled={saved.get('enabled')} scope={','.join(saved.get('scope') or [])}",
    )
    operation_logs.write_operation_log(
        db,
        module="outbound",
        action="proxy_update",
        status="success",
        trigger="manual",
        target_type="system_config",
        target_id="outbound_proxy",
        target_name="出站代理",
        summary=f"更新出站代理：enabled={saved.get('enabled')}，作用域={','.join(saved.get('scope') or []) or '无'}",
        detail={"enabled": saved.get("enabled"), "scope": saved.get("scope"), "no_proxy_count": len(saved.get("no_proxy") or [])},
    )
    db.commit()
    from app.services.resource_search import (
        _SELF_HOSTED_PROVIDER_KEYS,
        clear_suggestions_cache,
        outbound_probe_coordinator,
        provider_keys,
    )

    clear_suggestions_cache()
    if saved.get("enabled") and saved.get("url"):
        # 切换出站代理时重置非限流类熔断，但保留 HTTP 429 频率限制冷却，避免通过保存代理配置绕过退避
        for _key in (*provider_keys(), *_SELF_HOSTED_PROVIDER_KEYS):
            _reason = str(outbound_probe_coordinator.get_source_status(_key).get("cooldown_reason") or "")
            if "429" not in _reason and "频率限制" not in _reason:
                outbound_probe_coordinator.reset_source(_key)
    try:
        from app.extensions.runtime.telegram_bot_manager import telegram_bot_manager
        from app.services.telegram_user_monitor import telegram_user_monitor_manager

        telegram_bot_manager.reload()
        telegram_user_monitor_manager.reload()
    except Exception as exc:
        import logging

        logging.getLogger(__name__).debug("outbound proxy reload telegram managers failed: %s", exc)
    return outbound.mask_outbound_proxy_config(saved)


@router.post("/proxy/test", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_outbound_proxy_test(
    request: Request,
    payload: OutboundProxyTestIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    body = payload or OutboundProxyTestIn()
    try:
        res = outbound.test_outbound_proxy(
            db,
            override=body.model_dump(exclude_unset=True, exclude={"test_url"}),
            test_url=body.test_url,
        )
    except ValueError as exc:
        raise bad_request("OUTBOUND_PROXY_INVALID", str(exc)) from exc

    operation_logs.write_operation_log(
        db,
        module="outbound",
        action="proxy_test",
        status="success" if res.get("ok") else "failed",
        trigger="manual",
        target_type="system_config",
        target_id="outbound_proxy",
        target_name="出站代理探测",
        summary=str(res.get("message") or ""),
        error_message=res.get("error") if not res.get("ok") else None,
        duration_ms=int(res.get("latency_ms") or 0),
        detail={"mode": res.get("mode"), "egress_ip": res.get("egress_ip"), "error_code": res.get("error_code")},
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="outbound.proxy.test",
        target_type="system_config",
        target_id="outbound_proxy",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
        detail=f"mode={res.get('mode')} ip={res.get('egress_ip') or ''}",
    )
    db.commit()
    return res


@router.get("/egress", dependencies=[Depends(require_permissions(TASK_READ))])
def get_outbound_egress(db: Session = Depends(get_db)):
    return outbound.get_egress_status(db)
