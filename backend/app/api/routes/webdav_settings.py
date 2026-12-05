"""v2.45.0: 内置只读 WebDAV 管理台配置与多子账号 CRUD 接口（/api/webdav/*）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.net_safety import get_client_ip
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.services import audit
from app.services.webdav_accounts import (
    create_webdav_account,
    delete_webdav_account,
    get_webdav_config_public,
    save_webdav_global_config,
    update_webdav_account,
)
from app.services.webdav_service import list_media_library_top_dirs, run_webdav_self_test

router = APIRouter()


class WebDavGlobalConfigIn(BaseModel):
    enabled: bool = False
    public_base_url: str = Field(default="", max_length=512)
    default_allow_proxy_fallback: bool = False
    max_auth_failures_per_minute: int = Field(default=12, ge=3, le=120)


class WebDavAccountCreateIn(BaseModel):
    username: str = Field(min_length=2, max_length=64)
    password: str = Field(min_length=6, max_length=128)
    enabled: bool = True
    allowed_roots: list[str] = Field(default_factory=list)
    allow_proxy_fallback: bool | None = None
    note: str = Field(default="", max_length=200)


class WebDavAccountUpdateIn(BaseModel):
    username: str | None = Field(default=None, min_length=2, max_length=64)
    password: str | None = Field(default=None, max_length=128)
    enabled: bool | None = None
    allowed_roots: list[str] | None = None
    allow_proxy_fallback: bool | None = None
    clear_proxy_fallback_override: bool = False
    note: str | None = Field(default=None, max_length=200)


@router.get("/config", dependencies=[Depends(require_permissions(TASK_READ))])
def get_webdav_config(db: Session = Depends(get_db)) -> dict[str, object]:
    """查询内置只读 WebDAV 全局配置、多子账号、可用媒体目录与 Lucky/FRP 安全反代模板。"""
    data = get_webdav_config_public(db)
    data["available_roots"] = list_media_library_top_dirs(db)
    return data


@router.put("/config", dependencies=[Depends(require_permissions(TASK_WRITE))])
def put_webdav_config(
    request: Request,
    payload: WebDavGlobalConfigIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    data = save_webdav_global_config(db, payload.model_dump())
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="webdav.config.update",
        target_type="webdav",
        target_id="global",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    data["available_roots"] = list_media_library_top_dirs(db)
    return data


@router.post("/accounts", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_webdav_account(
    request: Request,
    payload: WebDavAccountCreateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    created = create_webdav_account(
        db,
        username=payload.username,
        password=payload.password,
        enabled=payload.enabled,
        allowed_roots=payload.allowed_roots,
        allow_proxy_fallback=payload.allow_proxy_fallback,
        note=payload.note,
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="webdav.account.create",
        target_type="webdav_account",
        target_id=str(created["id"]),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return created


@router.put("/accounts/{account_id}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def put_webdav_account(
    request: Request,
    account_id: str,
    payload: WebDavAccountUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    updated = update_webdav_account(
        db,
        account_id,
        username=payload.username,
        password=payload.password,
        enabled=payload.enabled,
        allowed_roots=payload.allowed_roots,
        allow_proxy_fallback=payload.allow_proxy_fallback,
        clear_proxy_fallback_override=payload.clear_proxy_fallback_override,
        note=payload.note,
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="webdav.account.update",
        target_type="webdav_account",
        target_id=str(account_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return updated


@router.delete("/accounts/{account_id}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def remove_webdav_account(
    request: Request,
    account_id: str,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    deleted = delete_webdav_account(db, account_id)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="webdav.account.delete",
        target_type="webdav_account",
        target_id=str(account_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return deleted


@router.post("/self-test", dependencies=[Depends(require_permissions(TASK_READ))])
def post_webdav_self_test(db: Session = Depends(get_db)) -> dict[str, object]:
    """一键自检 STRM 融合目录、PROPFIND 列举、虚拟视频 HEAD 200 与真 302 就绪状态。"""
    return run_webdav_self_test(db)
