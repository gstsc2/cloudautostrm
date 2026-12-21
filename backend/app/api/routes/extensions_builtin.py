"""v3.1.0 (UX31-INV-5): 官方内建扩展模块只读列表与开关切换薄路由（fat_route_db_calls=0）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlalchemy.orm import Session

from app.core.deps import (
    CurrentUser,
    get_current_user,
    require_any_permission,
)
from app.core.errors import forbidden
from app.core.net_safety import get_client_ip
from app.core.permissions import PLUGIN_READ, SYNC_READ, SYNC_WRITE, TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.extensions.runtime.task_scheduler import task_scheduler_manager
from app.services import audit, builtin_extensions

router = APIRouter()


class BuiltinExtensionToggleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool


@router.get(
    "/builtin-modules",
    dependencies=[Depends(require_any_permission(PLUGIN_READ, TASK_READ, SYNC_READ))],
)
def get_builtin_extension_modules(
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """纯只读获取官方内建扩展模块状态（零写锁、按 RBAC 分区过滤）。"""
    items = builtin_extensions.list_builtin_extension_modules(db, permissions=current.permissions)
    return {"items": items}


@router.patch(
    "/builtin-modules/{module_key}",
    dependencies=[Depends(require_any_permission(TASK_WRITE, SYNC_WRITE))],
)
def patch_builtin_extension_module(
    module_key: str,
    payload: BuiltinExtensionToggleIn,
    request: Request,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """启用或停用指定官方内建扩展模块，提交后热同步关联调度任务。"""
    spec = builtin_extensions.BUILTIN_MODULE_MAP.get(module_key)
    if spec is not None:
        write_perms = spec["write_permissions"]
        if not any(p in current.permissions for p in write_perms):
            raise forbidden("AUTH_FORBIDDEN", "权限不足", detail="|".join(write_perms))
    if spec and spec.get("pro_required") and payload.enabled:
        from app.services import pro_engine_bridge

        if module_key == "openlist_drive":
            from app.services.openlist_drive_plugin import OPENLIST_PRO_MESSAGE

            if not pro_engine_bridge.enabled("openlist"):
                raise forbidden("LICENSE_PRO_REQUIRED", OPENLIST_PRO_MESSAGE)
        else:
            pro_engine_bridge.require_pro(f"{spec['name']}属于 Pro 进阶能力，请在『设置 → 授权与版本』激活授权后使用")
    result = builtin_extensions.set_builtin_extension_enabled(
        db,
        module_key=module_key,
        enabled=bool(payload.enabled),
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="extensions.builtin.toggle",
        target_type="builtin_extension",
        target_id=module_key,
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"enabled={bool(payload.enabled)}",
    )
    db.commit()
    if module_key == "library_health":
        builtin_extensions.apply_builtin_extension_schedules(
            task_scheduler_manager,
            library_health_enabled=bool(payload.enabled),
        )
    elif module_key == "pt_qb":
        builtin_extensions.sync_pt_qb_schedules(task_scheduler_manager)
    elif module_key == "music_strm":
        builtin_extensions.sync_music_strm_schedules(task_scheduler_manager)
    elif module_key == "openlist_drive":
        from app.services.openlist_drive_plugin import notify_openlist_plugin_state_changed

        notify_openlist_plugin_state_changed(enabled=bool(payload.enabled))
    return {"ok": True, **result}
