from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, get_current_user_scoped, require_permissions, require_permissions_scoped
from app.core.net_safety import get_client_ip
from app.core.errors import bad_request
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.schemas.system_settings import (
    LoginBackgroundConfigOut,
    LoginBackgroundPublicOut,
    LoginBackgroundUpdateIn,
    SaveRuleConfigOut,
    SaveRuleConfigUpdateIn,
    UserUiPreferencesOut,
    UserUiPreferencesPatchIn,
)
from app.services import audit
from app.services.runtime_memory_profile import (
    MemoryProfileIn,
    MemoryProfileOut,
    get_runtime_memory_profile,
    update_runtime_memory_profile,
)
from app.services.login_background import (
    get_login_background_config,
    get_public_login_background,
    update_login_background_config,
)
from app.services.system_settings import (
    get_drama_quality_policy,
    get_or_create_system_config,
    load_save_rule_config,
    update_drama_quality_policy,
    update_save_rule_config,
)
from app.services.user_ui_preferences import (
    get_user_ui_preferences,
    update_user_ui_preferences,
)


router = APIRouter()
settings_router = APIRouter()


@router.get("/memory-profile", dependencies=[Depends(require_permissions(TASK_READ))])
def memory_profile(db: Session = Depends(get_db)) -> MemoryProfileOut:
    return get_runtime_memory_profile(db)


@router.put("/memory-profile", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def put_memory_profile(
    request: Request,
    payload: MemoryProfileIn,
    current: CurrentUser = Depends(get_current_user_scoped),
) -> MemoryProfileOut:
    return update_runtime_memory_profile(payload, actor_user_id=current.user.id, ip=get_client_ip(request))


@router.get("/save-rules", response_model=SaveRuleConfigOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_save_rule_config(db: Session = Depends(get_db)) -> SaveRuleConfigOut:
    item = get_or_create_system_config(db, config_key="save_rules")
    data = load_save_rule_config(item)
    return SaveRuleConfigOut(**data)


@router.patch("/save-rules", response_model=SaveRuleConfigOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def patch_save_rule_config(
    request: Request,
    payload: SaveRuleConfigUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SaveRuleConfigOut:
    item = update_save_rule_config(db, payload=payload.model_dump(exclude_unset=True))
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="system_settings.save_rules.update",
        target_type="system_config",
        target_id="save_rules",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    db.refresh(item)
    data = load_save_rule_config(item)
    return SaveRuleConfigOut(**data)


@router.get(
    "/login-background",
    response_model=LoginBackgroundConfigOut,
    dependencies=[Depends(require_permissions(TASK_READ))],
)
def get_login_background_settings(db: Session = Depends(get_db)) -> LoginBackgroundConfigOut:
    data = get_login_background_config(db)
    return LoginBackgroundConfigOut(**data)


@router.put(
    "/login-background",
    response_model=LoginBackgroundConfigOut,
    dependencies=[Depends(require_permissions(TASK_WRITE))],
)
def put_login_background_settings(
    request: Request,
    payload: LoginBackgroundUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> LoginBackgroundConfigOut:
    try:
        data = update_login_background_config(db, payload=payload.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise bad_request("VALIDATION_ERROR", str(exc)) from exc
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="system_settings.login_background.update",
        target_type="system_config",
        target_id="login_background",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"mode={data['mode']} category={data['douban_category']} urls={len(data['custom_urls'])}",
    )
    db.commit()
    return LoginBackgroundConfigOut(**data)


@router.get(
    "/login-background/preview",
    response_model=LoginBackgroundPublicOut,
    dependencies=[Depends(require_permissions(TASK_READ))],
)
def preview_login_background_settings(
    refresh: bool = Query(default=False),
    db: Session = Depends(get_db),
) -> LoginBackgroundPublicOut:
    data = get_public_login_background(db, force_refresh=refresh)
    return LoginBackgroundPublicOut(**data)


@router.get("/ui-preferences", response_model=UserUiPreferencesOut)
def get_my_ui_preferences(
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UserUiPreferencesOut:
    """v3.3.2 (UX-INV-4): 纯只读读取当前登录用户的 UI 偏好（零 INSERT、零写锁）。"""
    data = get_user_ui_preferences(db, user_id=current.user.id)
    return UserUiPreferencesOut(**data)


@router.patch("/ui-preferences", response_model=UserUiPreferencesOut)
def patch_my_ui_preferences(
    payload: UserUiPreferencesPatchIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UserUiPreferencesOut:
    """v3.3.2 (UX-INV-4): 强白名单浅合并更新当前登录用户的 UI 偏好（<= 8 KiB）。"""
    data = update_user_ui_preferences(
        db,
        user_id=current.user.id,
        patch=payload.model_dump(exclude_unset=True),
    )
    db.commit()
    return UserUiPreferencesOut(**data)


@settings_router.get(
    "/drama-quality-policy",
    dependencies=[Depends(require_permissions(TASK_READ))],
)
def get_drama_quality_policy_settings(db: Session = Depends(get_db)) -> dict[str, Any]:
    """v2.59.0 Stage 1: 读取全局与分档追剧/电影画质策略。"""
    return get_drama_quality_policy(db)


@settings_router.put(
    "/drama-quality-policy",
    dependencies=[Depends(require_permissions(TASK_WRITE))],
)
def put_drama_quality_policy_settings(
    request: Request,
    payload: dict[str, Any] = Body(...),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """v2.59.0 Stage 1: 更新全局与分档追剧/电影画质策略（严格边界校验 + 审计）。"""
    try:
        data = update_drama_quality_policy(db, payload=payload)
    except ValueError as exc:
        raise bad_request("VALIDATION_ERROR", str(exc)) from exc
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="system_settings.drama_quality_policy.update",
        target_type="system_config",
        target_id="drama_quality_policy",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"enabled={data['enabled']} scope={data['scope']} mode={data['defaults']['mode']}",
    )
    db.commit()
    return data
