"""音乐流 STRM 内建插件。"""
from fastapi import APIRouter, Depends, Request

from app.core.deps import CurrentUser, get_current_user_scoped, require_any_permission_scoped
from app.core.errors import bad_request, conflict
from app.core.net_safety import get_client_ip, scrub_sensitive_text
from app.core.permissions import SYNC_READ, SYNC_WRITE, TASK_READ, TASK_WRITE
from app.db.session import session_scope
from app.extensions.runtime.task_scheduler import task_scheduler_manager
from app.services import audit, builtin_extensions, pro_engine_bridge

router = APIRouter()
READ = [Depends(require_any_permission_scoped(TASK_READ, SYNC_READ))]
WRITE = [Depends(require_any_permission_scoped(TASK_WRITE, SYNC_WRITE))]
_MUSIC_PRO_MSG = "音乐流 STRM 属于 Pro 进阶能力，请在『设置 → 授权与版本』激活 Pro 后使用。"


@router.get("/config", dependencies=READ)
def get_config():
    from app.services.music_strm import config_store, jobs

    try:
        with session_scope(auto_commit=False) as db:
            options = config_store.config_options(db)
            enabled = builtin_extensions.is_builtin_module_enabled(db, "music_strm")
    except ValueError as exc:
        raise bad_request("VALIDATION_ERROR", scrub_sensitive_text(str(exc))) from exc
    history = jobs.status()["history"]
    return {**options, "enabled": enabled, "last_run": history[0] if history else None}


@router.put("/config", dependencies=WRITE)
def put_config(payload: dict, request: Request, current: CurrentUser = Depends(get_current_user_scoped)):
    from app.services.music_strm import config_store, jobs

    pro_engine_bridge.require_pro(_MUSIC_PRO_MSG)
    if jobs.status()["running"]:
        raise conflict("VALIDATION_ERROR", scrub_sensitive_text("请等待音乐同步结束后再修改设置。"))
    try:
        with session_scope() as db:
            config = config_store.save_config(db, payload)
            audit.write_audit_log(
                db, actor_user_id=current.user.id, action="music_strm.config.update",
                target_type="builtin_extension", target_id="music_strm", success=True,
                ip=get_client_ip(request), user_agent=request.headers.get("user-agent"),
                detail=scrub_sensitive_text("已更新音乐库设置。"),
            )
    except ValueError as exc:
        raise bad_request("VALIDATION_ERROR", scrub_sensitive_text(str(exc))) from exc
    builtin_extensions.sync_music_strm_schedules(task_scheduler_manager)
    return {"ok": True, "config": config}


@router.post("/preview", dependencies=WRITE)
def preview(payload: dict | None = None):
    from app.services.music_strm import config_store
    from app.services.music_strm.engine import MusicSync

    pro_engine_bridge.require_pro(_MUSIC_PRO_MSG)
    try:
        with session_scope(auto_commit=False) as db:
            config = config_store.load_config(db) if payload is None else config_store.validate_draft(db, payload)
        return MusicSync(config, dry_run=True).run()
    except ValueError as exc:
        raise bad_request("VALIDATION_ERROR", scrub_sensitive_text(str(exc))) from exc


@router.post("/run", dependencies=WRITE)
def run():
    from app.services.music_strm import jobs

    pro_engine_bridge.require_pro(_MUSIC_PRO_MSG)
    return jobs.submit()


@router.get("/status", dependencies=READ)
def status():
    from app.services.music_strm import jobs

    return jobs.status()


@router.post("/cancel", dependencies=WRITE)
def cancel():
    from app.services.music_strm import jobs

    pro_engine_bridge.require_pro(_MUSIC_PRO_MSG)
    return {"ok": True, "cancelled": jobs.cancel()}
