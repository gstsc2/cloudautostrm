"""HDHive 站点账号 API（挂载在 `/api/hdhive`）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.errors import bad_request, not_found
from app.core.net_safety import validate_outbound_url, get_client_ip
from app.core.permissions import TASK_READ, TASK_RUN, TASK_WRITE
from app.db.session import get_db
from app.models.hdhive_account import HDHiveAccount
from app.schemas.hdhive import (
    HDHiveAccountCreateIn,
    HDHiveAccountOut,
    HDHiveAccountUpdateIn,
    HDHiveUnlockIn,
)
from app.schemas.media_post import MASKED_TOKEN, mask_token
from app.services import audit
from app.services import hdhive as hdhive_service

router = APIRouter()


def _to_out(row: HDHiveAccount) -> HDHiveAccountOut:
    return HDHiveAccountOut(
        id=row.id,
        name=row.name,
        base_url=row.base_url,
        client_id=row.client_id,
        app_secret=mask_token(row.app_secret),
        access_token=mask_token(row.access_token),
        refresh_token=mask_token(row.refresh_token),
        role=row.role,
        points=int(row.points or 0),
        auto_unlock_max_points=int(row.auto_unlock_max_points or 0),
        checkin_enabled=bool(row.checkin_enabled),
        checkin_is_gambler=bool(row.checkin_is_gambler),
        enabled=bool(row.enabled),
        last_checkin_at=row.last_checkin_at,
        last_checkin_result=row.last_checkin_result,
        last_error=row.last_error,
        created_at=row.created_at,
    )


def _audit(db: Session, current: CurrentUser, request: Request, *, action: str, target_id: str) -> None:
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action=action,
        target_type="hdhive_account",
        target_id=target_id,
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )


@router.get("/accounts", response_model=list[HDHiveAccountOut], dependencies=[Depends(require_permissions(TASK_READ))])
def list_accounts(db: Session = Depends(get_db), current: CurrentUser = Depends(get_current_user)):
    rows = hdhive_service.list_hdhive_accounts(db)
    return [_to_out(r) for r in rows]


@router.post("/accounts", response_model=HDHiveAccountOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def create_account(
    request: Request,
    payload: HDHiveAccountCreateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    data = payload.model_dump()
    if data.get("base_url"):
        try:
            data["base_url"] = validate_outbound_url(data["base_url"])
        except ValueError as exc:
            raise bad_request("HDHIVE_URL_INVALID", str(exc)) from exc
    row = HDHiveAccount(**data)
    db.add(row)
    db.flush()
    _audit(db, current, request, action="hdhive.account.create", target_id=str(row.id))
    db.commit()
    db.refresh(row)
    return _to_out(row)


@router.patch("/accounts/{account_id:int}", response_model=HDHiveAccountOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def update_account(
    account_id: int,
    request: Request,
    payload: HDHiveAccountUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = db.get(HDHiveAccount, account_id)
    if row is None:
        raise not_found("HDHIVE_ACCOUNT_NOT_FOUND", "HDHive 账号不存在")
    data = payload.model_dump(exclude_unset=True)
    old_base_url = str(row.base_url or "").strip()
    url_cleared = False
    origin_changed = False
    if "base_url" in data:
        raw_new_url = str(data.get("base_url") or "").strip()
        if raw_new_url:
            try:
                norm_new_url = validate_outbound_url(raw_new_url)
            except ValueError as exc:
                raise bad_request("HDHIVE_URL_INVALID", str(exc)) from exc
            data["base_url"] = norm_new_url
            from app.core.net_safety import is_same_origin

            if not old_base_url or not is_same_origin(norm_new_url, old_base_url):
                origin_changed = True
        else:
            data["base_url"] = ""
            if old_base_url:
                url_cleared = True

    secret_fields = ("app_secret", "access_token", "refresh_token")
    if origin_changed:
        for sec in secret_fields:
            existing_val = str(getattr(row, sec, None) or "").strip()
            if not existing_val:
                continue
            in_raw = str(data.get(sec) or "").strip() if sec in data else ""
            if sec not in data or not in_raw or in_raw == MASKED_TOKEN or "****" in in_raw:
                raise bad_request(
                    "HDHIVE_URL_INVALID",
                    f"更换 HDHive 接口地址时必须重新填写 {sec}（安全策略禁止将已保存密钥发往其他主机）",
                )
    for sec in secret_fields:
        if sec in data:
            val = str(data.pop(sec) or "").strip()
            if val and val != MASKED_TOKEN and "****" not in val:
                setattr(row, sec, val)
            elif url_cleared:
                setattr(row, sec, None)
        elif url_cleared:
            setattr(row, sec, None)
    for k, v in data.items():
        setattr(row, k, v)
    _audit(db, current, request, action="hdhive.account.update", target_id=str(account_id))
    db.commit()
    db.refresh(row)
    return _to_out(row)


@router.delete("/accounts/{account_id:int}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def delete_account(
    account_id: int,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = db.get(HDHiveAccount, account_id)
    if row is None:
        raise not_found("HDHIVE_ACCOUNT_NOT_FOUND", "HDHive 账号不存在")
    db.delete(row)
    _audit(db, current, request, action="hdhive.account.delete", target_id=str(account_id))
    db.commit()
    return {"ok": True}


@router.post("/accounts/{account_id:int}/checkin", dependencies=[Depends(require_permissions(TASK_RUN))])
def post_checkin(
    account_id: int,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = db.get(HDHiveAccount, account_id)
    if row is None:
        raise not_found("HDHIVE_ACCOUNT_NOT_FOUND", "HDHive 账号不存在")
    res = hdhive_service.checkin_account(db, row)
    _audit(db, current, request, action="hdhive.account.checkin", target_id=str(account_id))
    db.commit()
    return res


@router.post("/accounts/{account_id:int}/unlock", dependencies=[Depends(require_permissions(TASK_RUN))])
def post_unlock(
    account_id: int,
    request: Request,
    payload: HDHiveUnlockIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = db.get(HDHiveAccount, account_id)
    if row is None:
        raise not_found("HDHIVE_ACCOUNT_NOT_FOUND", "HDHive 账号不存在")
    res = hdhive_service.unlock_resource(
        db,
        row,
        resource_id=payload.resource_id,
        cost_points=payload.cost_points,
    )
    _audit(db, current, request, action="hdhive.account.unlock", target_id=str(account_id))
    db.commit()
    return res
